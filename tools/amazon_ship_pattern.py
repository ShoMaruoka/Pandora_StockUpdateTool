"""Amazon の受注の配送方法を、商品の配送パターン（セラーセントラルの配送設定）から決める。読み取りだけ。

2026-12-09 担当者の要望: ロジレスは Amazon の受注をすべて佐川にする（12/4〜12/8 の 60 件すべて）。
商品の配送パターンの名前の末尾が（メール便）なら運送便CD=4（ネコポス）、（宅配便）なら 2（佐川）にしたい。
取込ツールは CSV の「配送方法」を決めるだけで、運送便CD は SO9610 が「ネコポス」を含むかで決める。

決め方（担当者と確認済み）:
- 注文の商品がすべてメール便ならネコポス。それ以外（宅配便が 1 つでもある、パターンが分からない商品がある）は佐川
- Amazon に問い合わせられなかったときも佐川（取込は止めず、呼び出し側が知らせる）

配送パターンは出品の merchant_shipping_group に ID で入っている（「移行された配送パターン」は legacy-template-id）。
名前は商品タイプ定義（Product Type Definitions）の enum / enumNames で引く（出品者ごとの一覧）。
購入者の個人情報は読まない（getOrderItems の SellerSKU だけを使う）。
"""
from __future__ import annotations

import json
import re
import time
from urllib.parse import quote, urlencode

AMAZON_CODE = re.compile(r"\d{3}-\d{7}-\d{7}")
MAIL_METHOD = "yamato_nekoposu"  # logiless_order_csv.DELIVERY_METHODS で「ヤマト運輸 ネコポス」になる
PARCEL_METHOD = "sagawa"  # 「佐川急便 飛脚宅配便」
MAIL, PARCEL = "メール便", "宅配便"
ORDER_ITEMS_INTERVAL = 2.1  # getOrderItems は毎秒 0.5 回まで
LISTING_INTERVAL = 0.25  # getListingsItem は毎秒 5 回まで


def is_amazon(code: str) -> bool:
    return AMAZON_CODE.fullmatch(str(code or "").strip()) is not None


def pattern_kind(name: str | None) -> str | None:
    """配送パターンの名前の末尾の（）から、メール便か宅配便か。分からなければ None。"""
    if not name:
        return None
    if MAIL in name:
        return MAIL
    if PARCEL in name:
        return PARCEL
    return None


def decide_method(kinds: list[str | None]) -> str:
    """すべてメール便ならネコポス、それ以外は佐川。"""
    return MAIL_METHOD if kinds and all(kind == MAIL for kind in kinds) else PARCEL_METHOD


def shipping_group_names(schema: dict) -> dict[str, str]:
    """商品タイプ定義のスキーマから、merchant_shipping_group の ID → 名前。"""
    found: dict[str, str] = {}

    def walk(node) -> None:
        if isinstance(node, dict):
            enum, names = node.get("enum"), node.get("enumNames")
            if isinstance(enum, list) and isinstance(names, list) and len(enum) == len(names):
                found.update({str(key): str(name) for key, name in zip(enum, names)})
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk((schema.get("properties") or {}).get("merchant_shipping_group") or {})
    return found


class ShipPatterns:
    """1 回の取込の中で使う。get(path) は SP-API の GET（JSON）、fetch(url) はスキーマの JSON を返す。
    出品が無い（404）ときは get が NotFound を上げる。"""

    def __init__(self, get, fetch, seller_id: str, marketplace_id: str, sleep=time.sleep) -> None:
        self.get = get
        self.fetch = fetch
        self.seller = quote(str(seller_id), safe="")
        self.seller_id = str(seller_id)
        self.marketplace = marketplace_id
        self.sleep = sleep
        self.groups: dict[str, tuple[str | None, str]] = {}  # SKU → (配送パターン ID, 商品タイプ)
        self.names: dict[str, str] = {}
        self.names_loaded = False
        self.called_orders = False

    def method_for(self, order_id: str) -> tuple[str, list[str]]:
        """(配送方法, 商品ごとの配送パターン名) を返す。問い合わせの失敗は例外のまま上げる。"""
        labels, kinds = [], []
        for sku in self.order_skus(order_id):
            group, product_type = self.group(sku)
            name = self.name(group, product_type) if group else None
            labels.append(name or (group or "配送パターンなし"))
            kinds.append(pattern_kind(name))
        return decide_method(kinds), labels

    def order_skus(self, order_id: str) -> list[str]:
        skus: list[str] = []
        token = None
        while True:
            if self.called_orders:
                self.sleep(ORDER_ITEMS_INTERVAL)
            self.called_orders = True
            query = "?" + urlencode({"NextToken": token}) if token else ""
            body = self.get(f"/orders/v0/orders/{quote(order_id, safe='')}/orderItems{query}")
            payload = body.get("payload") or {}
            skus += [str(item.get("SellerSKU") or "") for item in payload.get("OrderItems") or []]
            token = payload.get("NextToken")
            if not token:
                return [sku for sku in skus if sku]

    def group(self, sku: str) -> tuple[str | None, str]:
        if sku not in self.groups:
            self.sleep(LISTING_INTERVAL)
            query = urlencode({"marketplaceIds": self.marketplace, "includedData": "summaries,attributes"})
            try:
                item = self.get(f"/listings/2021-08-01/items/{self.seller}/{quote(sku, safe='')}?{query}")
            except NotFound:
                self.groups[sku] = (None, "")
                return self.groups[sku]
            values = [entry.get("value") for entry in (item.get("attributes") or {}).get("merchant_shipping_group") or []]
            types = [summary.get("productType") for summary in item.get("summaries") or [] if summary.get("productType")]
            self.groups[sku] = (str(values[0]) if values and values[0] else None, types[0] if types else "")
        return self.groups[sku]

    def name(self, group: str, product_type: str) -> str | None:
        """一覧に無い ID（新しく作られたパターン）なら、1 回だけ読み直す。"""
        if group not in self.names and not self.names_loaded and product_type:
            self.names.update(self.load_names(product_type))
            self.names_loaded = True
        return self.names.get(group)

    def load_names(self, product_type: str) -> dict[str, str]:
        query = urlencode({"marketplaceIds": self.marketplace, "sellerId": self.seller_id, "requirements": "LISTING", "locale": "ja_JP"})
        definition = self.get(f"/definitions/2020-09-01/productTypes/{quote(product_type, safe='')}?{query}")
        link = ((definition.get("schema") or {}).get("link") or {}).get("resource")
        if not link:
            raise ValueError("商品タイプ定義にスキーマのリンクがありません")
        return shipping_group_names(self.fetch(link))


class NotFound(Exception):
    """出品が無い（404）。"""


def make_patterns() -> ShipPatterns:
    """本番用。認証は在庫更新の amazon_listings を使う。"""
    from urllib.request import Request, urlopen

    import amazon_listings as al

    store = al._load_store()
    al._access_token(store)

    def get(path: str) -> dict:
        try:
            return al._sp_get(store, path)
        except SystemExit as exc:
            if isinstance(exc.code, str) and "(404)" in exc.code:
                raise NotFound(path.split("?")[0]) from None
            raise

    def fetch(url: str) -> dict:
        with urlopen(Request(url), timeout=60) as response:  # 署名つきの一時 URL（認証は要らない）
            return json.loads(response.read().decode("utf-8"))

    return ShipPatterns(get, fetch, store["seller_id"], al.MARKETPLACE_ID)
