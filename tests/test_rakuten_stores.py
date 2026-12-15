"""楽天・Yahoo 注文更新の店舗ごとの値。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from rakuten_stores import (  # noqa: E402
    ALL_STORES,
    RAKUTEN_STORES,
    customer_order_no,
    get_store,
)


class StoreTest(unittest.TestCase):
    def test_stores_in_scope(self):
        self.assertEqual(ALL_STORES, ("pandora", "pandoraplus", "lifeplaza", "yahoo"))
        self.assertEqual(RAKUTEN_STORES, ("pandora", "pandoraplus", "lifeplaza"))

    def test_customer_codes(self):
        self.assertEqual(get_store("pandora").customer_cd, "300")
        self.assertEqual(get_store("pandoraplus").customer_cd, "300")
        self.assertEqual(get_store("lifeplaza").customer_cd, "45009")
        self.assertEqual(get_store("yahoo").customer_cd, "300")

    def test_substatus_ids_match_rms(self):
        # 2026-12-14 getSubStatusList で確認した値
        expected = {
            "pandora": (209263, 188822, 188812),
            "pandoraplus": (315122, 315127, 315128),
            "lifeplaza": (22247, 23275, 20663),
        }
        for name, (thanks, ship_todo, ship_done) in expected.items():
            store = get_store(name)
            self.assertEqual(store.substatus_thanks, thanks, name)
            self.assertEqual(store.substatus_ship_todo, ship_todo, name)
            self.assertEqual(store.substatus_ship_done, ship_done, name)

    def test_order_prefix(self):
        self.assertEqual(get_store("pandora").order_prefix, "210619")
        self.assertEqual(get_store("pandoraplus").order_prefix, "431717")
        self.assertEqual(get_store("lifeplaza").order_prefix, "242335")

    def test_kind_and_files(self):
        self.assertEqual(get_store("pandora").kind, "rakuten")
        self.assertEqual(get_store("pandora").secret_file, "rakuten_pandora.json")
        self.assertEqual(get_store("yahoo").kind, "yahoo")
        self.assertEqual(get_store("yahoo").secret_file, "yahoo_order.json")
        self.assertEqual(get_store("yahoo").seller_id, "pandora")

    def test_unknown_store_stops(self):
        with self.assertRaises(SystemExit):
            get_store("uptown")

    def test_customer_order_no_rakuten(self):
        self.assertEqual(customer_order_no(get_store("pandora"), "210619-20261214-0123456789"), "0123456789")

    def test_customer_order_no_yahoo(self):
        self.assertEqual(customer_order_no(get_store("yahoo"), "pandora-10017120"), "dora-10017120")

    def test_customer_order_no_rejects_other_store(self):
        with self.assertRaises(ValueError):
            customer_order_no(get_store("pandora"), "431717-20261214-0123456789")
        with self.assertRaises(ValueError):
            customer_order_no(get_store("yahoo"), "other-10017120")


if __name__ == "__main__":
    unittest.main()
