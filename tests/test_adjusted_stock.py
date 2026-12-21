"""卸の倉庫の在庫（No.48 で ÷2 をやめた）と、既存の販売可能在庫計算への受け渡し。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))

from adjusted_stock import warehouse_stock  # noqa: E402
from engine import build_master, calc, parse_sku  # noqa: E402
from ship_kind import DIRECT, MAIL, PARCEL  # noqa: E402


class WarehouseStockTest(unittest.TestCase):
    def test_spec_example(self) -> None:
        rows = {120: 3, 400: 2, 405: 4, 110: 0, 150: 5}
        self.assertEqual(warehouse_stock(rows, PARCEL), 14)
        self.assertEqual(warehouse_stock(rows, MAIL), 5)

    def test_not_halved(self) -> None:
        self.assertEqual(warehouse_stock({120: 5}, PARCEL), 5)
        self.assertEqual(warehouse_stock({120: 1}, MAIL), 1)
        self.assertEqual(warehouse_stock({}, PARCEL), 0)

    def test_mail_uses_three_warehouses(self) -> None:
        self.assertEqual(warehouse_stock({405: 7, 150: 8}, MAIL), 0)
        self.assertEqual(warehouse_stock({120: 1, 400: 2, 110: 3, 405: 7, 150: 8}, MAIL), 6)

    def test_other_kinds_use_five_warehouses(self) -> None:
        rows = {120: 1, 400: 2, 405: 3, 110: 4, 150: 5}
        self.assertEqual(warehouse_stock(rows, PARCEL), 15)
        self.assertEqual(warehouse_stock(rows, DIRECT), 15)

    def test_fukuoka_is_excluded(self) -> None:
        self.assertEqual(warehouse_stock({120: 3, 400: 2, 180: 100}, PARCEL), 5)
        self.assertEqual(warehouse_stock({120: 3, 400: 2, 180: 100}, MAIL), 5)

    def test_none_is_zero(self) -> None:
        self.assertEqual(warehouse_stock({120: None, 400: "", 110: 2}, MAIL), 2)

    def test_existing_sku_rules_use_warehouse_stock(self) -> None:
        wholesale = warehouse_stock({120: 2, 400: 1, 405: 1, 110: 1, 150: 0, 180: 50}, PARCEL)
        master = build_master({"307679": wholesale}, {"307679": 4})

        direct, direct_status, _ = calc(parse_sku("307679"), master)
        quote, quote_status, _ = calc(parse_sku("2003739"), master)
        missing, missing_status, _ = calc(parse_sku("263860"), master)

        self.assertEqual(wholesale, 5)
        self.assertEqual((direct, direct_status), (9, "OK"))
        self.assertIsNone(quote)
        self.assertEqual(quote_status, "見積り構成未登録")
        self.assertIsNone(missing)
        self.assertEqual(missing_status, "WebCD未一致")


if __name__ == "__main__":
    unittest.main()
