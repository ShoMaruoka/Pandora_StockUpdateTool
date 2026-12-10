"""メルカリへ送るか止めるかの判断。外部APIには接続しない。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))

from engine import build_master, calc, parse_sku  # noqa: E402
from mercari_gate import MAX_STOCK, decide, planned_quantity  # noqa: E402


def variant(sku: str, stock: int, name: str = "商品") -> dict:
    return {"sku": sku, "stock": stock, "name": name, "variant_id": "v-" + sku, "product_id": "p-" + sku}


def master() -> dict:
    return build_master({"307679": 2, "263860": 3, "111111": 40}, {"263860": 1})


class PlannedQuantityTest(unittest.TestCase):
    def test_same_as_current_csv_for_each_sku_form(self) -> None:
        stock = master()
        for sku in ("307679", "263860", "307679-2", "111111x3", "111111X3", "263860d2", "263860/2"):
            expected, _status, _info = calc(parse_sku(sku), stock)
            self.assertEqual(planned_quantity(sku, stock, {})["quantity"], expected, sku)

    def test_webcd_is_kept_for_audit(self) -> None:
        self.assertEqual(planned_quantity("111111x3", master(), {})["webcd"], "111111")

    def test_undecided_sku_is_none(self) -> None:
        for sku in ("999999", "TESTD01", "abc", "111111x0"):
            self.assertIsNone(planned_quantity(sku, master(), {}), sku)

    def test_quote_uses_quote_result(self) -> None:
        quotes = {"2003739": {"quantity": 4, "webcd": "263860", "行番号": 1}}
        self.assertEqual(planned_quantity("2003739", master(), quotes), {"quantity": 4, "webcd": "263860"})

    def test_quote_without_result_is_none(self) -> None:
        self.assertIsNone(planned_quantity("2003739", master(), {}))

    def test_over_max_is_clamped(self) -> None:
        big = build_master({"307679": 30000}, {})
        self.assertEqual(MAX_STOCK, 9999)
        self.assertEqual(planned_quantity("307679", big, {})["quantity"], 9999)
        self.assertEqual(planned_quantity("307679d2", big, {})["quantity"], 9999)


class DecideTest(unittest.TestCase):
    def test_sends_changed_and_skips_same(self) -> None:
        result = decide([variant("307679", 1), variant("263860", 4)], master(), {})
        self.assertEqual(result.action, "sent")
        self.assertEqual(result.updates, [{"sku": "307679", "quantity": 2}])
        self.assertEqual(result.unchanged, ["263860"])
        self.assertEqual(result.sent, 1)
        self.assertEqual(result.listed, 2)

    def test_undecided_is_skipped_not_zeroed(self) -> None:
        result = decide([variant("999999", 5), variant("TESTD01", 5)], master(), {})
        self.assertEqual(result.updates, [])
        self.assertEqual(result.skipped, 2)

    def test_empty_code_is_not_a_target(self) -> None:
        result = decide([variant("", 5), variant("  ", 5), variant("307679", 1)], master(), {})
        self.assertEqual(result.listed, 1)
        self.assertEqual(result.skipped, 0)
        self.assertEqual(result.updates, [{"sku": "307679", "quantity": 2}])

    def test_duplicated_code_is_not_sent(self) -> None:
        result = decide([variant("307679", 1), variant("307679", 1), variant("263860", 1)], master(), {})
        self.assertEqual(result.duplicated, ["307679"])
        self.assertEqual(result.updates, [{"sku": "263860", "quantity": 4}])
        self.assertEqual(result.listed, 3)

    def test_previous_ten_going_to_zero_is_held(self) -> None:
        empty = build_master({"307679": 0}, {})
        result = decide([variant("307679", 10)], empty, {})
        self.assertEqual(result.updates, [])
        self.assertEqual([row["sku"] for row in result.held], ["307679"])
        self.assertEqual(result.reason, "急減 1件")

    def test_previous_under_ten_going_to_zero_is_sent(self) -> None:
        empty = build_master({"307679": 0}, {})
        result = decide([variant("307679", 9)], empty, {})
        self.assertEqual(result.updates, [{"sku": "307679", "quantity": 0}])
        self.assertEqual(result.held, [])

    def test_drop_under_eighty_percent_is_sent(self) -> None:
        stock = build_master({"307679": 3}, {})
        result = decide([variant("307679", 10)], stock, {})
        self.assertEqual(result.updates, [{"sku": "307679", "quantity": 3}])

    def test_clamped_same_as_current_is_unchanged(self) -> None:
        big = build_master({"307679": 30000}, {})
        result = decide([variant("307679", 9999)], big, {})
        self.assertEqual(result.unchanged, ["307679"])
        self.assertEqual(result.updates, [])


if __name__ == "__main__":
    unittest.main()
