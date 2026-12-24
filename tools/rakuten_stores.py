"""楽天・Yahoo 注文更新の店舗ごとの値。

仕様: docs/楽天注文更新_仕様.md「今のツールがしていること」「サブステータスの ID（RMS で確認）」「Yahoo（今のツール）」
アップタウンは担当外なので入れない（2026-12-14 決定）。
"""
from __future__ import annotations

import re

from dataclasses import dataclass


@dataclass(frozen=True)
class Store:
    name: str
    label: str  # 通知に出す店舗名
    kind: str  # "rakuten" または "yahoo"
    customer_cd: str  # 基幹の得意先CD
    secret_file: str
    order_prefix: str = ""  # 楽天の注文番号の先頭（店舗番号）
    substatus_thanks: int = 0  # サンクス【未】
    substatus_ship_todo: int = 0  # 送り状番号反映【未】
    substatus_ship_done: int = 0  # 送り状番号反映【済】
    seller_id: str = ""  # Yahoo のストアアカウント
    substatus_maker: int = 0  # メーカー納期未（No.67）
    substatus_wait: int = 0  # 発送待ち（No.67）


_STORES = {
    "pandora": Store("pandora", "パンドラ", "rakuten", "300", "rakuten_pandora.json", "210619", 209263, 188822, 188812,
                     substatus_maker=151426, substatus_wait=151425),
    "pandoraplus": Store("pandoraplus", "パンドラ＋", "rakuten", "300", "rakuten_pandoraplus.json", "431717", 315122, 315127, 315128,
                         substatus_maker=315125, substatus_wait=315124),
    "lifeplaza": Store("lifeplaza", "ライフプラザ", "rakuten", "45009", "rakuten_lifeplaza.json", "242335", 22247, 23275, 20663,
                        substatus_maker=296314, substatus_wait=21558),
    "yahoo": Store("yahoo", "Yahoo", "yahoo", "300", "yahoo_order.json", seller_id="pandora"),
}

ALL_STORES = tuple(_STORES)
RAKUTEN_STORES = tuple(name for name, store in _STORES.items() if store.kind == "rakuten")

YAHOO_CUSTOMER_MARK = "dora"


def get_store(name: str) -> Store:
    try:
        return _STORES[name]
    except KeyError:
        raise SystemExit(f"知らない店舗です: {name}（{', '.join(ALL_STORES)}）") from None


def customer_order_no(store: Store, order_no: str) -> str:
    """モールの注文番号から、基幹の客先注文番号を出す。

    楽天は最後の「-」の後ろ（例 210619-20261214-0123456789 → 0123456789）。
    Yahoo は「dora」から後ろ（例 pandora-10017120 → dora-10017120）。
    """
    text = str(order_no).strip()
    if store.kind == "rakuten":
        if not text.startswith(store.order_prefix + "-") or text.count("-") < 2:
            raise ValueError(f"{store.label} の注文番号ではありません: {text}")
        return text.rsplit("-", 1)[1]
    if not text.startswith(store.seller_id + "-"):
        raise ValueError(f"{store.label} の注文番号ではありません: {text}")
    return text[text.index(YAHOO_CUSTOMER_MARK):]


RAKUTEN_ORDER_PATTERN = re.compile(r"^(\d{6})-\d{8}-\d+$")


def rakuten_store_for(order_ref: str) -> Store | None:
    """楽天の注文番号（店舗番号-8 桁-数字）なら、その店舗。楽天 3 店舗のどれでもなければ None（No.51）。"""
    match = RAKUTEN_ORDER_PATTERN.match(str(order_ref or "").strip())
    if not match:
        return None
    for name in RAKUTEN_STORES:
        if _STORES[name].order_prefix == match.group(1):
            return _STORES[name]
    return None
