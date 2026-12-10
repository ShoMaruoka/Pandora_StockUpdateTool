"""カート喪失・利益判定 Task C1: Amazon で取れるかを読み取りだけで確かめる。

価格・出品・数量は変えない。呼ぶのは次の読み取りだけ:
- 出品レポート（GET_MERCHANT_LISTINGS_ALL_DATA）
- getCompetitiveSummary（Product Pricing 2022-05-01、20 ASIN ずつ）
- getPricing（Product Pricing v0、自社 SKU の価格・ポイント）
- getMyFeesEstimates（Product Fees v0、見積だけ）

使い方: py -3 testtools\\cart_probe.py <出力フォルダ> [--batches 3]
出力フォルダに、応答の JSON と出品レポートを置く（自社の Seller ID は *** に置き換える）。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import amazon_listings as al  # noqa: E402
import amazon_report as ar  # noqa: E402

SUMMARY_PATH = "/batches/products/pricing/2022-05-01/items/competitiveSummary"
SUMMARY_URI = "/products/pricing/2022-05-01/items/competitiveSummary"
SUMMARY_SIZE = 20
SUMMARY_INTERVAL = 30.5  # 0.033 回/秒


def call(store: dict, label: str, fn):
    """エラーは止めずに記録する（403 ならロールが無い）。"""
    started = time.monotonic()
    try:
        result = fn()
        ok = True
    except SystemExit as exc:
        result = {"error": str(exc.code)}
        ok = False
    seconds = round(time.monotonic() - started, 1)
    print(f"[{label}] {'OK' if ok else 'NG'} {seconds}s" + ("" if ok else " " + result["error"][:300]))
    return ok, result, seconds


def save(out: Path, name: str, data, store: dict) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=1)
    (out / name).write_text(al._redact(text, store), encoding="utf-8")


def listing_rows(raw: bytes) -> list[dict]:
    text = ar.decode_report(raw)
    return list(csv.DictReader(io.StringIO(text), delimiter="\t"))


def pick(row: dict, *names: str) -> str:
    for name in names:
        if name in row:
            return (row.get(name) or "").strip()
    return ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("out")
    parser.add_argument("--batches", type=int, default=3)
    parser.add_argument("--reuse", action="store_true", help="出力フォルダの listings.tsv を使い、レポートを作らない")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    store = al._load_store()
    al._access_token(store)
    my_id = store["seller_id"]

    # 1. 出品レポート
    if args.reuse:
        raw = (out / "listings.tsv").read_bytes()
    else:
        print("出品レポートを作っています（数分かかります）")
        report = ar.fetch_report(store)
        if report["state"] != "DONE":
            print("出品レポートを取れませんでした:", report.get("state"), report.get("error", ""))
            return 1
        raw = report["raw"]
        (out / "listings.tsv").write_bytes(raw)
    rows = listing_rows(raw)
    headers = list(rows[0].keys()) if rows else []
    print("見出し:", ", ".join(headers))
    channel = Counter(pick(r, "fulfillment-channel", "フルフィルメント・チャネル", "フルフィルメント・チャンネル") for r in rows)
    status = Counter(pick(r, "status", "ステータス") for r in rows)
    print("行数", len(rows), "チャネル", dict(channel), "状態", dict(status))
    active = [
        r for r in rows
        if pick(r, "fulfillment-channel", "フルフィルメント・チャネル", "フルフィルメント・チャンネル") in ("DEFAULT", "")
        and pick(r, "status", "ステータス") in ("Active", "出品中")
    ]
    # 商品IDタイプ 1 は ASIN、4 は JAN（ASIN は getPricing などで引く）
    def asin(r: dict) -> str:
        return pick(r, "asin1", "ASIN 1") or (pick(r, "商品ID") if pick(r, "商品IDタイプ") == "1" else "")
    asins = sorted({asin(r) for r in active} - {""})
    print("商品IDタイプ（出品中）:", dict(Counter(pick(r, "商品IDタイプ") for r in active)))
    points = Counter("0" if (pick(r, "ポイント") or "0") == "0" else "あり" for r in active)
    print("ポイント（出品中）:", dict(points))
    with_qty = [r for r in active if (pick(r, "quantity", "数量") or "0").isdigit() and int(pick(r, "quantity", "数量") or "0") > 0]
    print(f"自社出荷・出品中 SKU {len(active)}、うち数量>0 {len(with_qty)}、ASIN {len(asins)}")
    minutes = len(asins) / SUMMARY_SIZE * SUMMARY_INTERVAL / 60
    print(f"全 ASIN のカート取得の見込み: {minutes:.0f} 分")
    stats = {"rows": len(rows), "channel": dict(channel), "status": dict(status), "active_sku": len(active),
             "active_sku_qty": len(with_qty), "asins": len(asins), "minutes": round(minutes)}

    # 2. getCompetitiveSummary（数量>0 の ASIN から）
    sample = sorted({asin(r) for r in with_qty} - {""})[: SUMMARY_SIZE * args.batches]
    summaries = []
    times = []
    for n in range(0, len(sample), SUMMARY_SIZE):
        if n:
            time.sleep(SUMMARY_INTERVAL)
        body = {"requests": [
            {"asin": a, "marketplaceId": al.MARKETPLACE_ID,
             "includedData": ["featuredBuyingOptions", "referencePrices", "lowestPricedOffers"],
             "method": "GET", "uri": SUMMARY_URI}
            for a in sample[n:n + SUMMARY_SIZE]]}
        ok, result, seconds = call(store, f"competitiveSummary {n // SUMMARY_SIZE + 1}", lambda: al._sp_json(store, "POST", SUMMARY_PATH, body))
        times.append(seconds)
        summaries.append(result)
        if not ok:
            break
    save(out, "competitive_summary.json", summaries, store)
    states = Counter()
    for batch in summaries:
        for resp in batch.get("responses", []):
            body = resp.get("body") or {}
            status_code = (resp.get("status") or {}).get("statusCode")
            options = body.get("featuredBuyingOptions") or []
            sellers = [o.get("sellerId") for fbo in options for o in (fbo.get("segmentedFeaturedOffers") or [])]
            if status_code != 200:
                states[f"HTTP{status_code}"] += 1
            elif not sellers:
                states["NO_FEATURED"] += 1
            elif my_id in sellers:
                states["WON"] += 1
            else:
                states["LOST"] += 1
    print("カート状態（試し）:", dict(states), "1 回の時間:", times)
    stats["summary_states"] = dict(states)
    stats["summary_seconds"] = times

    # 3. getPricing v0（自社 SKU の価格とポイント）
    skus = [pick(r, "seller-sku", "出品者SKU") for r in with_qty][:20]
    query = urlencode({"MarketplaceId": al.MARKETPLACE_ID, "ItemType": "Sku", "Skus": ",".join(skus)})
    ok, pricing, _ = call(store, "getPricing", lambda: al._sp_get(store, "/products/pricing/v0/price?" + query))
    save(out, "pricing.json", pricing, store)

    # 4. getMyFeesEstimates（今の価格で 5 SKU）
    price_of = {pick(r, "seller-sku", "出品者SKU"): pick(r, "price", "価格") for r in with_qty}
    fee_body = [
        {"FeesEstimateRequest": {
            "MarketplaceId": al.MARKETPLACE_ID, "IsAmazonFulfilled": False, "Identifier": f"probe-{i}",
            "PriceToEstimateFees": {"ListingPrice": {"CurrencyCode": "JPY", "Amount": float(price_of[s] or 0)}}},
         "IdType": "SellerSKU", "IdValue": s}
        for i, s in enumerate(skus[:5]) if price_of.get(s)]
    ok, fees, _ = call(store, "getMyFeesEstimates", lambda: al._sp_json(store, "POST", "/products/fees/v0/feesEstimate", fee_body))
    save(out, "fees.json", fees, store)
    save(out, "stats.json", stats, store)
    print("出力:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
