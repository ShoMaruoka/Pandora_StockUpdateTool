"""Amazonへ送るか止めるかの判断。外部APIには接続しない。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))

from amazon_gate import decide  # noqa: E402
from engine import build_master  # noqa: E402
from ship_kind import DIRECT, MAIL, PARCEL  # noqa: E402


def master() -> dict:
    return build_master({"307679": 2, "263860": 3}, {})


class AmazonGateTest(unittest.TestCase):
    def test_severe_drop_skips_only_that_sku(self) -> None:
        listings = [
            {"sku": "307679", "default_quantity": 10},
            {"sku": "263860", "default_quantity": 1},
        ]
        result = decide(listings, master(), declared_count=2)
        self.assertEqual(result.action, "sent")
        self.assertEqual(result.updates, [{"sku": "263860", "quantity": 3, "channel": "DEFAULT"}])
        self.assertEqual([row["sku"] for row in result.held], ["307679"])
        self.assertEqual(result.sent, 1)

    def test_previous_under_ten_going_to_zero_is_sent(self) -> None:
        empty = build_master({"307679": 0}, {})
        result = decide([{"sku": "307679", "default_quantity": 9}], empty, declared_count=1)
        self.assertEqual(result.updates, [{"sku": "307679", "quantity": 0, "channel": "DEFAULT"}])
        self.assertEqual(result.held, [])

    def test_previous_ten_going_to_zero_is_held(self) -> None:
        empty = build_master({"307679": 0}, {})
        result = decide([{"sku": "307679", "default_quantity": 10}], empty, declared_count=1)
        self.assertEqual(result.updates, [])
        self.assertEqual([row["sku"] for row in result.held], ["307679"])

    def test_same_quantity_is_not_sent(self) -> None:
        listings = [
            {"sku": "307679", "default_quantity": 2},
            {"sku": "263860", "default_quantity": 4},
        ]
        result = decide(listings, master(), declared_count=2)
        self.assertEqual(result.updates, [{"sku": "263860", "quantity": 3, "channel": "DEFAULT"}])
        self.assertEqual(result.unchanged, ["307679"])
        self.assertEqual(result.sent, 1)
        self.assertEqual(result.skipped, 0)
        self.assertEqual(result.held, [])

    def test_zero_to_zero_is_not_sent(self) -> None:
        empty = build_master({"307679": 0}, {})
        result = decide([{"sku": "307679", "default_quantity": 0}], empty, declared_count=1)
        self.assertEqual(result.updates, [])
        self.assertEqual(result.unchanged, ["307679"])

    def test_zero_previous_quantity_is_not_a_drop(self) -> None:
        stock = build_master({"307679": 3}, {})
        listings = [{"sku": "307679", "default_quantity": 0}]
        result = decide(listings, stock, declared_count=1)
        self.assertEqual(result.action, "sent")
        self.assertEqual(result.updates, [{"sku": "307679", "quantity": 3, "channel": "DEFAULT"}])
        self.assertEqual(result.held, [])

    def test_short_listing_fails_without_updates(self) -> None:
        listings = [{"sku": "263860", "default_quantity": 3}]
        result = decide(listings, master(), declared_count=2)
        self.assertEqual(result.action, "failed")
        self.assertEqual(result.updates, [])
        self.assertEqual(result.sent, 0)

    def test_quote_and_unknown_sku_are_skipped(self) -> None:
        listings = [
            {"sku": "2003739", "default_quantity": 20},
            {"sku": "999999", "default_quantity": 4},
            {"sku": "263860", "default_quantity": 1},
        ]
        result = decide(listings, master(), declared_count=3)
        self.assertEqual(result.action, "sent")
        self.assertEqual(result.skipped, 2)
        self.assertEqual(result.updates, [{"sku": "263860", "quantity": 3, "channel": "DEFAULT"}])
        self.assertTrue(all(row["channel"] == "DEFAULT" for row in result.updates))



class ShipKindGateTest(unittest.TestCase):
    """No.48: 配送の区分で在庫を選び、メーカー直送は送らない。"""

    PARCEL_MASTER = build_master({"307679": 14, "263860": 20}, {})
    MAIL_MASTER = build_master({"307679": 5, "263860": 1}, {})

    def run_gate(self, listings, kinds, quotes=None, mail_quotes=None):
        return decide(
            listings,
            self.PARCEL_MASTER,
            declared_count=len(listings),
            quotes=quotes,
            kinds=kinds,
            mail_master=self.MAIL_MASTER,
            mail_quotes=mail_quotes,
        )

    def test_mail_uses_mail_master_and_parcel_uses_parcel_master(self) -> None:
        listings = [{"sku": "307679", "default_quantity": 3}, {"sku": "263860", "default_quantity": 3}]
        result = self.run_gate(listings, {"307679": MAIL, "263860": PARCEL})
        self.assertEqual({row["sku"]: row["quantity"] for row in result.updates}, {"307679": 5, "263860": 20})

    def test_direct_is_not_sent_and_not_held(self) -> None:
        # 前回 50 から 0 でも、メーカー直送は急減に数えない
        listings = [{"sku": "307679", "default_quantity": 50}, {"sku": "263860", "default_quantity": 3}]
        result = self.run_gate(listings, {"307679": DIRECT, "263860": PARCEL})
        self.assertEqual(result.direct, ["307679"])
        self.assertEqual(result.held, [])
        self.assertEqual(result.skipped, 0)
        self.assertNotIn("307679", result.unchanged)
        self.assertEqual([row["sku"] for row in result.updates], ["263860"])
        self.assertEqual(result.reason, "")

    def test_mail_drop_is_held(self) -> None:
        listings = [{"sku": "263860", "default_quantity": 10}]
        result = self.run_gate(listings, {"263860": MAIL})
        self.assertEqual([row["sku"] for row in result.held], ["263860"])

    def test_missing_kind_is_not_sent(self) -> None:
        listings = [{"sku": "307679", "default_quantity": 3}, {"sku": "263860", "default_quantity": 3}]
        result = self.run_gate(listings, {"263860": PARCEL})
        self.assertEqual(result.no_pattern, ["307679"])
        self.assertEqual(result.skipped, 1)
        self.assertEqual([row["sku"] for row in result.updates], ["263860"])

    def test_quote_uses_quotes_of_its_kind(self) -> None:
        listings = [{"sku": "2003739", "default_quantity": 1}, {"sku": "1888415", "default_quantity": 1}]
        result = self.run_gate(
            listings,
            {"2003739": PARCEL, "1888415": MAIL},
            quotes={"2003739": {"quantity": 8}, "1888415": {"quantity": 9}},
            mail_quotes={"2003739": {"quantity": 2}, "1888415": {"quantity": 4}},
        )
        self.assertEqual({row["sku"]: row["quantity"] for row in result.updates}, {"2003739": 8, "1888415": 4})

    def test_without_kinds_everything_is_parcel(self) -> None:
        result = decide([{"sku": "307679", "default_quantity": 3}], self.PARCEL_MASTER, declared_count=1)
        self.assertEqual(result.updates[0]["quantity"], 14)
        self.assertEqual(result.direct, [])


if __name__ == "__main__":
    unittest.main()
