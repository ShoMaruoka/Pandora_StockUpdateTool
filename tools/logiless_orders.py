"""ロジレスの受注を取る（注残取込 logiless_mall 用）。読み取りだけ。

取得条件は、取込担当が画面で落としていた条件（docs/ロジレス画面キャプチャ.png）を API に置き換えたもの。
- 伝票ステータス: 入金待ち・引当待ち。キャンセルは外す（2026-12-02 決定）
  画面の「確認待ち」は伝票ステータスではなく waiting_for_confirmation フラグで、該当の受注は上の2つに含まれる。
  「入荷待ち」は伝票ステータスの値として API に無い。
- 店舗は絞らない。
- 範囲はロジレスに登録された日時（created_at）で区切る（2026-12-03 決定）。受注日時（ordered_at）はモールでの注文時刻で、
  ロジレスに届くまで最大 21 分遅れていた（1 週間 918 件で確認）。受注日時で区切ると、届いたときには区切りを過ぎていて拾えない。
"""
from __future__ import annotations

import time
from datetime import datetime
from urllib.parse import urlencode

from logiless_api import get_with_retry, refresh_if_needed

# ロジレスは知らないステータス値でもエラーにせず 0 件を返す。打ち間違えに気づけないので、ここで固定する。
DOCUMENT_STATUSES = ("WaitingForPayment", "WaitingForAllocation")
PAGE_LIMIT = 500  # API の上限
PAGE_INTERVAL_SECONDS = 1.0  # ロジレスの目安は 1 秒 1 リクエスト程度
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def orders_path(page: int, since: datetime, until: datetime) -> str:
    query = urlencode(
        {
            "limit": PAGE_LIMIT,
            "page": page,
            "document_status": ",".join(DOCUMENT_STATUSES),
            "created_at_from": since.strftime(TIME_FORMAT),
            "created_at_to": until.strftime(TIME_FORMAT),
        }
    )
    return "/sales_orders?" + query


def fetch_orders(store: dict, api_get, refresh, *, since: datetime, until: datetime, now: float | None = None, sleep=time.sleep) -> list[dict]:
    """since〜until（両端を含む）にロジレスへ登録された、入金待ち・引当待ちの受注を全件取る。件数が合わなければ止める。"""
    refresh_if_needed(store, refresh, now)
    orders: list[dict] = []
    page = 1
    while True:
        if page > 1:
            sleep(PAGE_INTERVAL_SECONDS)
        body = get_with_retry(store, orders_path(page, since, until), api_get, refresh, "受注取得")
        chunk = body.get("data") or []
        total = int(body.get("total_count") or 0)
        orders.extend(chunk)
        if not chunk or len(orders) >= total:
            break
        page += 1
    return check_orders(orders, total)


def code_path(code: str) -> str:
    """受注コード 1 つで引く。伝票ステータスや登録日時では絞らない（住所待ちで保留した受注の読み直し用）。"""
    return "/sales_orders?" + urlencode({"limit": 5, "code": code})


def fetch_orders_by_code(store: dict, api_get, refresh, codes, *, now: float | None = None, sleep=time.sleep) -> dict[str, dict]:
    """受注コードごとに 1 回ずつ引く。受注コードが完全に一致した受注だけを返す（見つからなければ入れない）。"""
    codes = list(codes)
    if not codes:
        return {}
    refresh_if_needed(store, refresh, now)
    found: dict[str, dict] = {}
    for index, code in enumerate(codes):
        if index:
            sleep(PAGE_INTERVAL_SECONDS)
        body = get_with_retry(store, code_path(code), api_get, refresh, "保留中の受注の取得")
        for order in body.get("data") or []:
            if str(order.get("code") or "").strip() == code:
                found[code] = order
    return found


def check_orders(orders: list[dict], total_count: int) -> list[dict]:
    codes = [str(order.get("code") or "").strip() for order in orders]
    if any(not code for code in codes):
        raise ValueError("受注コードが空の受注があります。")
    seen: set[str] = set()
    for code in codes:
        if code in seen:
            raise ValueError(f"受注コードが重複しています: {code}")
        seen.add(code)
    if len(orders) != total_count:
        raise ValueError(f"件数が一致しません。API {total_count} 件、取得 {len(orders)} 件")
    for order, code in zip(orders, codes):
        if order.get("document_status") not in DOCUMENT_STATUSES:
            raise ValueError(f"条件外の伝票ステータスが返りました: {code} {order.get('document_status')}")
    return orders
