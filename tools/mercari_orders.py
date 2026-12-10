"""メルカリShops の注文の読み取りと、発送の 3 段階（新 API 群だけを使う）。

仕様: docs/メルカリ出荷通知_仕様.md「メルカリ側の API の変更」「メルカリの注文の状態」「送る手順」

旧 API 群（注文の旧型・旧発送完了・旧送り状番号の更新）は 2026 年 12 月末〜2027 年初頭に廃止予定のため使わない。
購入者の住所・氏名の項目は問い合わせに入れない。
どの関数も call（mercari_shops.call と同じ形）を引数で受け取り、テストでは偽物を渡す。
"""
from __future__ import annotations

from mercari_shops import ApiRejected

LIST_SIZE = 100  # orderTransactions の 1 回の上限（101 件以上は BAD_USER_INPUT。2026-12-09 確認）
SHIPPING_LIST_SIZE = 20  # orderShippings の 1 回の上限（50 は BAD_USER_INPUT。2026-12-10 サンドボックスで確認）
STATUS_CREATED = "CREATED"
STATUS_DONE = frozenset({"COMPLETING", "COMPLETED"})

ORDER_QUERY = """
query($id: ID!) {
  orderTransaction(id: $id) {
    id
    status
    products { productId unshippedQuantity shippingMethod variant { id skuCode } }
  }
}
"""
WAITING_QUERY = """
query($first: Int, $after: String) {
  orderTransactions(first: $first, after: $after, statuses: [WAITING_FOR_SHIPPING]) {
    edges { node { id } }
    pageInfo { hasNextPage endCursor }
  }
}
"""
SHIPPINGS_QUERY = """
query($id: ID, $first: Int, $after: String) {
  orderShippings(orderTransactionId: $id, first: $first, after: $after) {
    edges { node { id status trackingCode } }
    pageInfo { hasNextPage endCursor }
  }
}
"""
CREATE_MUTATION = """
mutation($input: CreateOrderShippingInput!) {
  createOrderShipping(input: $input) { orderShipping { id status } }
}
"""
TRACKING_MUTATION = """
mutation($input: UpdateOrderShippingTrackingCodeInput!) {
  updateOrderShippingTrackingCode(input: $input) { orderShipping { id trackingCode } }
}
"""
COMPLETE_MUTATION = """
mutation($input: CompleteOrderShippingInput!) {
  completeOrderShipping(input: $input) { orderShippingId }
}
"""


def _default_call(client, query, variables=None):
    from mercari_shops import call

    return call(client, query, variables)


def get_order(client: dict, order_id: str, *, call=_default_call) -> dict | None:
    """注文の状態と商品。見つからなければ None。mercari_ship_rules が読む形にそろえて返す。"""
    try:
        data, _usage = call(client, ORDER_QUERY, {"id": order_id})
    except ApiRejected as exc:
        if exc.code == "NOT_FOUND":
            return None
        raise
    found = data.get("orderTransaction")
    if not found:
        return None
    products = []
    for item in found.get("products") or []:
        variant = item.get("variant") or {}
        products.append({
            "productId": str(item.get("productId") or ""),
            "variantId": str(variant.get("id") or ""),
            "skuCode": str(variant.get("skuCode") or ""),
            "unshipped": int(item.get("unshippedQuantity") or 0),
            "method": str(item.get("shippingMethod") or ""),
        })
    return {"id": str(found.get("id") or order_id), "status": str(found.get("status") or ""), "products": products}


def list_waiting(client: dict, *, call=_default_call) -> list[str]:
    """発送待ちの注文番号をすべて読む（TW230 に注文番号が無い送り状があるときだけ使う）。"""
    nodes = _all_pages(lambda after: call(client, WAITING_QUERY, {"first": LIST_SIZE, "after": after})[0].get("orderTransactions"),
                       "発送待ちの注文一覧")
    ids = [str(node.get("id") or "") for node in nodes]
    print(f"waiting orders {len(ids)}")
    return [i for i in ids if i]


def list_shippings(client: dict, order_id: str, *, call=_default_call) -> list[dict]:
    """注文の荷物（id・status・trackingCode）。"""
    return _all_pages(lambda after: call(client, SHIPPINGS_QUERY, {"id": order_id, "first": SHIPPING_LIST_SIZE, "after": after})[0]
                      .get("orderShippings"), "荷物の一覧")


def created_shipping_ids(shippings: list[dict]) -> list[str]:
    return [str(s.get("id")) for s in shippings if s.get("status") == STATUS_CREATED and s.get("id")]


def is_done(shippings: list[dict], shipping_id: str) -> bool:
    """その荷物が発送完了（COMPLETING・COMPLETED）になっているか。エラーが返っても済んでいることがあるため確かめる。"""
    return any(str(s.get("id")) == str(shipping_id) and s.get("status") in STATUS_DONE for s in shippings)


def create_shipping(client: dict, key: str, order_id: str, products: list[dict], *, call=_default_call) -> str:
    """荷物を作り、荷物の ID を返す。同じキー・同じ内容で送り直すと、同じ荷物が返る。"""
    if not products:
        raise SystemExit("荷物に入れる商品がありません")
    variables = {"input": {"idempotencyKey": key, "orderTransactionId": order_id, "products": products}}
    data, _usage = call(client, CREATE_MUTATION, variables)
    shipping = (data.get("createOrderShipping") or {}).get("orderShipping") or {}
    shipping_id = str(shipping.get("id") or "")
    if not shipping_id:
        raise SystemExit("荷物を作った応答に荷物の ID がありません")
    return shipping_id


def set_tracking(client: dict, order_id: str, shipping_id: str, tracking: str, *, call=_default_call) -> None:
    variables = {"input": {"orderTransactionId": order_id, "orderShippingId": shipping_id, "trackingCode": tracking}}
    call(client, TRACKING_MUTATION, variables)


def complete(client: dict, order_id: str, shipping_id: str, *, call=_default_call) -> None:
    call(client, COMPLETE_MUTATION, {"input": {"orderTransactionId": order_id, "orderShippingId": shipping_id}})


def _all_pages(fetch, label: str) -> list[dict]:
    """ページ送りの一覧を最後まで読む。カーソルが空か、同じカーソルが繰り返したら止める。"""
    nodes: list[dict] = []
    after = None
    seen: set[str] = set()
    while True:
        found = fetch(after) or {}
        nodes += [edge.get("node") or {} for edge in found.get("edges") or []]
        info = found.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return nodes
        cursor = str(info.get("endCursor") or "")
        if not cursor or cursor in seen:
            raise SystemExit(f"{label}の次のページを読めませんでした")
        seen.add(cursor)
        after = cursor
