"""在庫更新（Amazon・メルカリ）の卸の倉庫の在庫。倉庫の在庫の合計そのもの（÷2 しない）。

2026-12-21 No.48 で、5 倉庫の合計を 2 で割って切り上げる「調整在庫」をやめた。
配送の区分（ship_kind）で使う倉庫を選ぶ。仕様: docs/夜間在庫更新_仕様.md「倉庫の在庫」。
"""
from __future__ import annotations

from ship_kind import MAIL

# 横浜倉庫・大阪第１倉庫・大阪第２倉庫・西日本配送センター・東日本配送センター。福岡倉庫(180)は入れない。
PARCEL_WAREHOUSES = (120, 400, 405, 110, 150)
# 「倉庫（メール便）」の SKU は 横浜倉庫・大阪第１倉庫・西日本配送センター だけ。
MAIL_WAREHOUSES = (120, 400, 110)


def warehouse_stock(warehouses: dict, kind: str) -> int:
    """区分の倉庫の在庫の合計。メール便は 3 倉庫、それ以外は 5 倉庫。"""
    codes = MAIL_WAREHOUSES if kind == MAIL else PARCEL_WAREHOUSES
    return sum(int(warehouses.get(code) or 0) for code in codes)
