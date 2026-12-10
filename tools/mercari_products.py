"""メルカリの商品一覧の読み取りと、在庫数の送信。

read_all と send_all は、API を呼ぶ関数を引数で受け取る。テストでは偽物を渡す。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from mercari_shops import ApiRejected

# 1 ページの商品数。SKU まで読むと 1＋2×件数 ポイント。500 件は断られた（2026-12-09 サンドボックス）。
PAGE_SIZE = 200
# updateProductVariants の 1 回の上限。
BATCH_SIZE = 20
# 1 件ずつでも断られた SKU がこれを超えたら、異常とみなして止める。
MAX_REJECTED = 20
# 前回使えた夜からこの割合以上減った一覧は使わない。
DROP_PERCENT = 10


class ListUnavailable(Exception):
    """商品一覧を最後まで読めなかった。一部だけの一覧では送らない。"""


class TooManyRejected(SystemExit):
    """断られた SKU が多すぎる。理由の文字列を code に持つ（ほかの止める理由と同じ扱い）。"""

    def __init__(self, sent: int, rejected: list) -> None:
        super().__init__(f"メルカリが受け付けなかった SKU が {MAX_REJECTED} 件を超えたため止めました")
        self.sent = sent
        self.rejected = rejected


@dataclass
class SendResult:
    sent: int = 0
    rejected: list = field(default_factory=list)  # (item, reason)


def read_all(fetch_page, page_size: int = PAGE_SIZE) -> list[dict]:
    """fetch_page(after, first) を最後のページまで呼び、SKU の一覧にする。"""
    rows: list[dict] = []
    after = None
    seen: set[str] = set()
    while True:
        try:
            result = fetch_page(after, page_size)
        except (Exception, SystemExit) as exc:
            raise ListUnavailable(f"商品一覧を最後まで読めませんでした（{len(rows)} SKU まで）") from exc
        for item in result.get("products") or []:
            for variant in item.get("variants") or []:
                rows.append(
                    {
                        "sku": str(variant.get("skuCode") or "").strip(),
                        "stock": int(variant.get("stockQuantity") or 0),
                        "name": str(item.get("name") or ""),
                        "variant_id": str(variant.get("id") or ""),
                        "product_id": str(item.get("id") or ""),
                    }
                )
        if not result.get("has_next"):
            return rows
        cursor = str(result.get("end_cursor") or "")
        if not cursor or cursor in seen:
            raise ListUnavailable("商品一覧の次のページを読めませんでした")
        seen.add(cursor)
        after = cursor


def check_count(count: int, previous: dict) -> str:
    """前回使えた夜の SKU 数から 10% 以上減っていれば理由。初回は比べない。"""
    before = int(previous.get("variants") or 0)
    if before <= 0:
        return ""
    if (before - count) * 100 >= before * DROP_PERCENT:
        return f"商品一覧の SKU 数が前回より 10% 以上減っています（前回 {before}、今回 {count}）"
    return ""


def load_counts(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_counts(path, variants: int) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"variants": int(variants)}), encoding="utf-8")


def send_all(updates: list[dict], send_batch, *, on_sent, on_rejected=None) -> SendResult:
    """20 件ずつ送る。断られた回は1件ずつ送り直し、断られた SKU だけ飛ばす。

    ApiRejected 以外の失敗（通信・認証など）は、そのまま呼び出し元へ投げる。送れた分は on_sent で先に渡してある。
    """
    result = SendResult()
    for start in range(0, len(updates), BATCH_SIZE):
        batch = updates[start : start + BATCH_SIZE]
        try:
            send_batch(batch)
        except ApiRejected:
            for item in batch:
                try:
                    send_batch([item])
                except ApiRejected as exc:
                    result.rejected.append((item, exc.reason))
                    if on_rejected is not None:
                        on_rejected((item, exc.reason))
                    if len(result.rejected) > MAX_REJECTED:
                        raise TooManyRejected(result.sent, result.rejected)
                    continue
                result.sent += 1
                on_sent([item])
            continue
        result.sent += len(batch)
        on_sent(list(batch))
    return result


# ---- 本物の API 呼び出し（mercari_shops.call を使う） ----

PRODUCTS_QUERY = """query($first: Int, $after: String) {
  products(first: $first, after: $after) {
    edges { node { id name variants { id skuCode stockQuantity } } }
    pageInfo { hasNextPage endCursor }
  }
}"""
UPDATE_MANY = """mutation($inputs: [UpdateProductVariantsInput!]!) {
  updateProductVariants(inputs: $inputs) { productVariants { skuCode stockQuantity } }
}"""
UPDATE_ONE = """mutation($by: ProductVariantBy!, $input: UpdateProductVariantInput!) {
  updateProductVariant(by: $by, input: $input) { productVariant { skuCode stockQuantity } }
}"""
READ_ONE = """query($by: ProductVariantBy!) {
  productVariant(by: $by) { skuCode stockQuantity }
}"""
MAX_STOCK = 9999


def _default_call(client, query, variables=None):
    from mercari_shops import call

    return call(client, query, variables)


def fetch_page(client: dict, after, first: int, *, call=_default_call) -> dict:
    """商品一覧を1ページ読む。read_all に渡す形で返す。"""
    data, usage = call(client, PRODUCTS_QUERY, {"first": int(first), "after": after})
    found = data.get("products") or {}
    info = found.get("pageInfo") or {}
    print(f"page {len(found.get('edges') or [])} cost {usage.get('cost')} remaining {usage.get('remaining')}")
    return {
        "products": [edge.get("node") or {} for edge in found.get("edges") or []],
        "has_next": bool(info.get("hasNextPage")),
        "end_cursor": str(info.get("endCursor") or ""),
    }


def _input(item: dict) -> dict:
    quantity = int(item["quantity"])
    if not 0 <= quantity <= MAX_STOCK:
        raise SystemExit(f"在庫数が範囲外です（{item['sku']} {quantity}）")
    return {"by": {"skuCode": str(item["sku"])}, "input": {"stockQuantity": quantity}}


def send_batch(client: dict, batch: list[dict], *, call=_default_call) -> None:
    """20 件までの在庫数を送る。送るのは stockQuantity だけ。"""
    if len(batch) > BATCH_SIZE:
        raise SystemExit(f"1 回に送れるのは {BATCH_SIZE} 件までです")
    inputs = [_input(item) for item in batch]
    call(client, UPDATE_MANY, {"inputs": inputs})


def send_one(client: dict, item: dict, *, call=_default_call) -> None:
    """1 件だけ送り、読み戻して一致を確かめる（--sku 用）。"""
    payload = _input(item)
    call(client, UPDATE_ONE, payload)
    data, _usage = call(client, READ_ONE, {"by": payload["by"]})
    actual = (data.get("productVariant") or {}).get("stockQuantity")
    if actual is None or int(actual) != int(item["quantity"]):
        raise SystemExit(f"読み戻した在庫数が一致しません（{item['sku']} 送った数 {item['quantity']}、読み戻した数 {actual}）")
