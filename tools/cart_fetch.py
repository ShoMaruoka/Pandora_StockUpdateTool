"""カート喪失・利益判定の Amazon からの取得（Task C4）。読み取りだけ。

呼ぶのは次の読み取りだけで、価格・出品・数量は変えない（仕様 Boundaries）。
- 出品レポート（GET_MERCHANT_LISTINGS_ALL_DATA）: 既存の amazon_report.fetch_report を使い、ここで列を読む
- getCompetitiveSummary（Product Pricing 2022-05-01）: 20 ASIN ずつ、約 30 秒に 1 回
- getPricing（Product Pricing v0）: 自社 SKU の価格・送料・ポイント・ASIN（JAN で出品した SKU の ASIN もここで引く）
- getMyFeesEstimates（Product Fees v0）: カート価格での手数料の見積（税抜。2026-12-10 担当者確認）

取れなかったものは UNKNOWN か「無い」にする。0 や最安値で埋めない。
"""
from __future__ import annotations

import csv
import io
import time
from decimal import Decimal, InvalidOperation
from typing import Callable
from urllib.parse import urlencode

import amazon_report as ar
from amazon_ship_pattern import pattern_kind
from cart_rules import cart_state

D = Decimal
MARKETPLACE_ID = "A1VC38T7YXB528"

SUMMARY_PATH = "/batches/products/pricing/2022-05-01/items/competitiveSummary"
SUMMARY_URI = "/products/pricing/2022-05-01/items/competitiveSummary"
SUMMARY_SIZE = 20
SUMMARY_INTERVAL = 30.5  # 0.033 回/秒
MAX_FAILED_BATCHES = 3  # 続けて失敗したら止める（ロールが無い 403 などで 1 時間待たない）

PRICING_PATH = "/products/pricing/v0/price"
PRICING_SIZE = 20
PRICING_INTERVAL = 2.1  # 0.5 回/秒

FEES_PATH = "/products/fees/v0/feesEstimate"
FEES_SIZE = 20
FEES_INTERVAL = 2.1  # 0.5 回/秒

# アクセストークンは 1 時間で切れる。全件の取得は約 70 分かかるので、途中で取り直す（2026-12-10 の全件試験で後半がすべて失敗）
TOKEN_REFRESH_SECONDS = 45 * 60

Call = Callable[..., object]

COLUMNS = {
    "sku": ("seller-sku", "出品者SKU"),
    "name": ("item-name", "商品名"),
    "price": ("price", "価格"),
    "quantity": ("quantity", "数量"),
    "id_type": ("product-id-type", "商品IDタイプ"),
    "product_id": ("product-id", "商品ID"),
    "asin1": ("asin1",),
    "channel": ("fulfillment-channel", "フルフィルメント・チャネル", "フルフィルメント・チャンネル", "フルフィルメントチャネル"),
    "group": ("merchant-shipping-group",),
    "points": ("ポイント", "points"),
    "status": ("status", "ステータス"),
}
ACTIVE = ("Active", "出品中")
MERCHANT = ("DEFAULT", "")
ASIN_TYPE = "1"
JAN_TYPE = "4"


def _decimal(text: str) -> Decimal | None:
    text = (text or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return D(text)
    except InvalidOperation:
        return None


def _int(text: str) -> int | None:
    value = _decimal(text)
    return None if value is None or value != value.to_integral_value() else int(value)


def parse_listings(raw: bytes) -> list[dict]:
    """出品レポートを SKU ごとの辞書にする。数値が空欄なら None（0 にしない）。"""
    reader = csv.reader(io.StringIO(ar.decode_report(raw)), delimiter="\t")
    headers = [h.strip() for h in next(reader, [])]
    index = {}
    for key, names in COLUMNS.items():
        for name in names:
            if name in headers:
                index[key] = headers.index(name)
                break
    if "sku" not in index:
        raise ValueError("出品レポートに出品者SKUの列がありません")
    rows = []
    for values in reader:
        if not any(values):
            continue

        def cell(key: str) -> str:
            pos = index.get(key)
            return values[pos].strip() if pos is not None and pos < len(values) else ""

        id_type, product_id = cell("id_type"), cell("product_id")
        asin = cell("asin1") or (product_id if id_type == ASIN_TYPE else "")
        group = cell("group")
        rows.append({
            "sku": cell("sku"),
            "name": cell("name"),
            "asin": asin,
            "jan": product_id if id_type == JAN_TYPE else "",
            "price": _decimal(cell("price")),
            "quantity": _int(cell("quantity")),
            "points": _decimal(cell("points")),
            "shipping_group": group,
            "shipping_kind": pattern_kind(group),
            "status": cell("status"),
            "active": cell("status") in ACTIVE and cell("channel") in MERCHANT,
        })
    return rows


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _error(exc: BaseException) -> str:
    code = exc.code if isinstance(exc, SystemExit) else exc
    return str(code)[:300]


def fetch_summaries(asins: list[str], call: Call, my_seller_id: str, sleep=time.sleep) -> dict:
    """ASIN ごとのカート状態。失敗した塊の ASIN は UNKNOWN（理由付き）にして続ける。"""
    states: dict[str, dict] = {}
    failed = consecutive = 0
    aborted = False
    batches = list(_chunks(list(asins), SUMMARY_SIZE))
    for number, batch in enumerate(batches):
        if aborted:
            for asin in batch:
                states[asin] = {"state": "UNKNOWN", "other_share": None, "featured": None, "error": "中止（続けて失敗）"}
            continue
        if number:
            sleep(SUMMARY_INTERVAL)
        body = {"requests": [
            {"asin": asin, "marketplaceId": MARKETPLACE_ID,
             "includedData": ["featuredBuyingOptions", "referencePrices", "lowestPricedOffers"],
             "method": "GET", "uri": SUMMARY_URI}
            for asin in batch]}
        try:
            result = call("POST", SUMMARY_PATH, body)
        except SystemExit as exc:
            failed += 1
            consecutive += 1
            for asin in batch:
                states[asin] = {"state": "UNKNOWN", "other_share": None, "featured": None, "error": _error(exc)}
            aborted = consecutive >= MAX_FAILED_BATCHES
            continue
        consecutive = 0
        by_asin = {}
        for item in (result or {}).get("responses") or []:
            asin = ((item or {}).get("body") or {}).get("asin")
            if asin:
                by_asin[asin] = item
        for asin in batch:
            state = cart_state(by_asin.get(asin), my_seller_id)
            if asin not in by_asin:
                state["error"] = "応答に無い"
            states[asin] = state
    return {"states": states, "failed_batches": failed, "aborted": aborted}


def _money(value: dict | None) -> Decimal | None:
    if not isinstance(value, dict) or value.get("Amount") is None:
        return None
    return D(str(value["Amount"]))


def fetch_pricing(skus: list[str], call: Call, sleep=time.sleep) -> dict[str, dict]:
    """SKU → 自社の今の価格・送料・ポイント・ASIN。取れなかった SKU は入れない。"""
    found: dict[str, dict] = {}
    for number, batch in enumerate(_chunks(list(skus), PRICING_SIZE)):
        if number:
            sleep(PRICING_INTERVAL)
        query = urlencode({"MarketplaceId": MARKETPLACE_ID, "ItemType": "Sku", "Skus": ",".join(batch)})
        try:
            result = call("GET", f"{PRICING_PATH}?{query}")
        except SystemExit:
            continue
        for item in (result or {}).get("payload") or []:
            if item.get("status") != "Success" or not item.get("SellerSKU"):
                continue
            product = item.get("Product") or {}
            offers = product.get("Offers") or []
            buying = (offers[0].get("BuyingPrice") or {}) if offers else {}
            points = buying.get("Points")
            found[item["SellerSKU"]] = {
                "asin": ((product.get("Identifiers") or {}).get("MarketplaceASIN") or {}).get("ASIN") or "",
                "price": _money(buying.get("ListingPrice")),
                "shipping": _money(buying.get("Shipping")),
                "points": _money((points or {}).get("PointsMonetaryValue")) if points else (D(0) if offers else None),
            }
    return found


def _amount(price: Decimal) -> int | float:
    return int(price) if price == price.to_integral_value() else float(price)


def fetch_fees(requests: list[tuple[str, Decimal]], call: Call, sleep=time.sleep, failures: list | None = None) -> dict[str, dict]:
    """(SKU, 税込価格) → その価格での手数料の見積（税抜）。取れなかった SKU は入れない。

    呼び出しに失敗した塊は failures にエラー文を足す（「一部失敗」にするため）。
    """
    found: dict[str, dict] = {}
    for number, batch in enumerate(_chunks(list(requests), FEES_SIZE)):
        if number:
            sleep(FEES_INTERVAL)
        prices = dict(batch)
        body = [
            {"FeesEstimateRequest": {
                "MarketplaceId": MARKETPLACE_ID, "IsAmazonFulfilled": False, "Identifier": sku,
                "PriceToEstimateFees": {"ListingPrice": {"CurrencyCode": "JPY", "Amount": _amount(price)}}},
             "IdType": "SellerSKU", "IdValue": sku}
            for sku, price in batch]
        try:
            result = call("POST", FEES_PATH, body)
        except SystemExit as exc:
            if failures is not None:
                failures.append(_error(exc))
            continue
        for item in result or []:
            sku = (item.get("FeesEstimateIdentifier") or {}).get("IdValue")
            fee = _money((item.get("FeesEstimate") or {}).get("TotalFeesEstimate"))
            if item.get("Status") == "Success" and sku in prices and fee is not None:
                found[sku] = {"price": prices[sku], "fee": fee}
    return found


def short_error(exc: BaseException, store: dict) -> str:
    """ログ・保存用のエラー文。認証情報と Seller ID は *** にする。"""
    import amazon_listings as al

    return al._redact(_error(exc), store)


def make_caller(store: dict, clock=time.monotonic) -> Call:
    """既存の認証・やり直し（429・5xx）を使う呼び出し。

    トークンを取った時刻（store["token_at"]、clock の値）から 45 分たったら取り直す。
    403 が返ったときは、1 回だけ取り直してやり直す（切れたトークンのため）。
    """
    import amazon_listings as al

    store.setdefault("token_at", clock())

    def refresh() -> None:
        al._access_token(store)
        store["token_at"] = clock()

    def send(method: str, path: str, body):
        if method == "GET":
            return al._sp_get(store, path)
        return al._sp_json(store, method, path, body)

    def call(method: str, path: str, body=None):
        if clock() - store["token_at"] >= TOKEN_REFRESH_SECONDS:
            refresh()
        try:
            return send(method, path, body)
        except SystemExit as exc:
            if "(403)" not in str(exc.code):
                raise
            refresh()
            return send(method, path, body)

    return call
