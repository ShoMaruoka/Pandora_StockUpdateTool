"""配送の区分と配送パターンの表（No.48）。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))

import ship_kind as sk  # noqa: E402

NOW = datetime(2026, 12, 21, 11, 0, 0)


class KindOfTest(unittest.TestCase):
    def test_names(self) -> None:
        self.assertEqual(sk.kind_of("メーカー直送（宅配便）"), sk.DIRECT)
        self.assertEqual(sk.kind_of("倉庫（メール便）"), sk.MAIL)
        for name in (
            "移行された配送パターン（倉庫-宅配便）",
            "上町出荷（宅配便）",
            "上町出荷（メール便）",
            "T2K出荷（宅配便）",
            "T2K出荷（メール便）",
            "",
            None,
            "新しいパターン",
        ):
            self.assertEqual(sk.kind_of(name), sk.PARCEL, name)

    def test_spaces_are_ignored(self) -> None:
        self.assertEqual(sk.kind_of(" 倉庫（メール便） "), sk.MAIL)
        self.assertEqual(sk.kind_of("メーカー直送（宅配便）\t"), sk.DIRECT)

    def test_unknown(self) -> None:
        self.assertTrue(sk.is_unknown("新しいパターン"))
        self.assertFalse(sk.is_unknown(""))
        self.assertFalse(sk.is_unknown(None))
        self.assertFalse(sk.is_unknown("T2K出荷（メール便）"))


class TableTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "output" / sk.TABLE_NAME

    def tearDown(self) -> None:
        self.dir.cleanup()

    def test_round_trip(self) -> None:
        sk.save_table(self.path, {"201430": "メーカー直送（宅配便）", "1888415": "倉庫（メール便）"}, NOW)
        table = sk.load_table(self.path, NOW + timedelta(hours=3))
        self.assertTrue(table["ok"])
        self.assertEqual(table["groups"]["201430"], "メーカー直送（宅配便）")
        self.assertEqual(table["created_at"], NOW)
        self.assertFalse(self.path.with_name(self.path.name + ".tmp").exists())

    def test_missing(self) -> None:
        table = sk.load_table(self.path, NOW)
        self.assertFalse(table["ok"])
        self.assertIn("ありません", table["reason"])

    def test_broken(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{", encoding="utf-8")
        table = sk.load_table(self.path, NOW)
        self.assertFalse(table["ok"])
        self.assertIn("読めません", table["reason"])

    def test_too_old(self) -> None:
        sk.save_table(self.path, {"201430": ""}, NOW)
        self.assertTrue(sk.load_table(self.path, NOW + timedelta(days=7))["ok"])
        table = sk.load_table(self.path, NOW + timedelta(days=7, seconds=1))
        self.assertFalse(table["ok"])
        self.assertIn("古すぎます", table["reason"])


class MercariKindTest(unittest.TestCase):
    GROUPS = {
        "200560": "倉庫（メール便）",
        "200560x5": "移行された配送パターン（倉庫-宅配便）",
        "201430": "メーカー直送（宅配便）",
        "205173x2": "メーカー直送（宅配便）",
        "300100": "倉庫（メール便）",
        "1888415": "倉庫（メール便）",
    }

    def kind(self, sku: str) -> tuple[str, str]:
        return sk.mercari_kind(sku, self.GROUPS, sk.webcd_kinds(self.GROUPS))

    def test_same_sku(self) -> None:
        self.assertEqual(self.kind("200560"), (sk.MAIL, "同じ SKU"))
        self.assertEqual(self.kind("200560x5"), (sk.PARCEL, "同じ SKU"))
        self.assertEqual(self.kind("201430"), (sk.DIRECT, "同じ SKU"))
        self.assertEqual(self.kind("1888415"), (sk.MAIL, "同じ SKU"))

    def test_same_webcd(self) -> None:
        self.assertEqual(self.kind("300100x2"), (sk.MAIL, "同じ WebCD"))
        self.assertEqual(self.kind("205173"), (sk.DIRECT, "同じ WebCD"))

    def test_split_webcd_is_parcel(self) -> None:
        self.assertEqual(self.kind("200560x3"), (sk.PARCEL, "WebCD で区分が分かれた"))

    def test_not_on_amazon_is_parcel(self) -> None:
        self.assertEqual(self.kind("999998"), (sk.PARCEL, "Amazon に無い"))
        self.assertEqual(self.kind("1999999"), (sk.PARCEL, "Amazon に無い"))

    def test_label(self) -> None:
        self.assertEqual(sk.label(sk.MAIL, "同じ SKU"), "メール便（同じ SKU）")
        self.assertEqual(sk.label(sk.DIRECT), "メーカー直送")


if __name__ == "__main__":
    unittest.main()
