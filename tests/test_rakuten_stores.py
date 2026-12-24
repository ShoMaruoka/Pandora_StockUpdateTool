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

    def test_direct_substatus_ids_match_rms(self):
        expected = {"pandora": (151426, 151425), "pandoraplus": (315125, 315124), "lifeplaza": (296314, 21558)}
        for name, ids in expected.items():
            store = get_store(name)
            self.assertEqual((store.substatus_maker, store.substatus_wait), ids, name)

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


class RakutenStoreForTest(unittest.TestCase):
    def test_rakuten_orders(self):
        from rakuten_stores import rakuten_store_for
        self.assertEqual(rakuten_store_for("210619-20261204-0901123786").name, "pandora")
        self.assertEqual(rakuten_store_for(" 431717-20261204-1 ").name, "pandoraplus")
        self.assertEqual(rakuten_store_for("242335-20261204-0901123786").name, "lifeplaza")

    def test_others(self):
        from rakuten_stores import rakuten_store_for
        for ref in ("249-0854022-3910237", "pandora-10032491", "999999-20261204-1", "210619-2026124-1", "", None):
            self.assertIsNone(rakuten_store_for(ref), ref)

    def test_api_prefixes_match(self):
        """API（C#）の楽天の店舗番号が rakuten_stores と同じこと。ずれたら落ちる。"""
        import re
        from rakuten_stores import RAKUTEN_STORES, get_store
        source = (Path(__file__).resolve().parents[1] / "server" / "OrderWarnings.Api" / "RmsMemo.cs").read_text(encoding="utf-8")
        found = set(re.findall(r'"(\d{6})"', source[source.index("RakutenPrefixes"):]))
        self.assertEqual(found, {get_store(n).order_prefix for n in RAKUTEN_STORES})


if __name__ == "__main__":
    unittest.main()
