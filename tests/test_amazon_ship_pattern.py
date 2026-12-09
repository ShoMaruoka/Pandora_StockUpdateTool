"""Amazon の配送パターン（メール便／宅配便）から配送方法を決める。API へは接続しない。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from amazon_ship_pattern import (  # noqa: E402
    MAIL_METHOD,
    PARCEL_METHOD,
    NotFound,
    ShipPatterns,
    decide_method,
    is_amazon,
    pattern_kind,
    shipping_group_names,
)

# 2026-12-09 に商品タイプ定義から読んだ名前（ID は架空）
SCHEMA = {
    "properties": {
        "merchant_shipping_group": {
            "items": {
                "properties": {
                    "value": {
                        "enum": ["mail-1", "parcel-1", "maker-1", "legacy-template-id"],
                        "enumNames": ["倉庫（メール便）", "上町出荷（宅配便）", "メーカー直送（宅配便）", "移行された配送パターン（倉庫-宅配便）"],
                    }
                }
            }
        },
        "item_name": {"items": {"properties": {"value": {"enum": ["x"], "enumNames": ["関係ない"]}}}},
    }
}


class RuleTest(unittest.TestCase):
    def test_amazon_order_codes(self) -> None:
        self.assertTrue(is_amazon("503-8007641-1234250"))
        self.assertFalse(is_amazon("210619-20261208-0106225504"))  # 楽天
        self.assertFalse(is_amazon("pandora-10000001"))

    def test_kind_from_the_name(self) -> None:
        self.assertEqual(pattern_kind("T2K出荷（メール便）"), "メール便")
        self.assertEqual(pattern_kind("移行された配送パターン（倉庫-宅配便）"), "宅配便")
        self.assertIsNone(pattern_kind("新しいパターン"))
        self.assertIsNone(pattern_kind(None))

    def test_mail_only_when_every_item_is_mail(self) -> None:
        self.assertEqual(decide_method(["メール便", "メール便"]), MAIL_METHOD)
        self.assertEqual(decide_method(["メール便", "宅配便"]), PARCEL_METHOD)  # 混在は宅配便
        self.assertEqual(decide_method(["メール便", None]), PARCEL_METHOD)  # 分からない商品があれば宅配便
        self.assertEqual(decide_method([]), PARCEL_METHOD)

    def test_names_come_only_from_the_shipping_group(self) -> None:
        names = shipping_group_names(SCHEMA)
        self.assertEqual(names["legacy-template-id"], "移行された配送パターン（倉庫-宅配便）")
        self.assertNotIn("x", names)


class FakeAmazon:
    def __init__(self, orders: dict, listings: dict) -> None:
        self.orders = orders  # 注文番号 → SKU の一覧
        self.listings = listings  # SKU → 配送パターン ID（None はパターンなし。無い SKU は 404）
        self.paths: list[str] = []
        self.fetched = 0

    def get(self, path: str) -> dict:
        self.paths.append(path)
        url = urlparse(path)
        if url.path.startswith("/orders/v0/orders/"):
            order_id = url.path.split("/")[4]
            return {"payload": {"OrderItems": [{"SellerSKU": sku} for sku in self.orders[order_id]]}}
        if url.path.startswith("/listings/"):
            sku = url.path.rsplit("/", 1)[1]
            if sku not in self.listings:
                raise NotFound(sku)
            group = self.listings[sku]
            attributes = {"merchant_shipping_group": [{"value": group}]} if group else {}
            return {"summaries": [{"productType": "WALKING_STICK"}], "attributes": attributes}
        if url.path.startswith("/definitions/"):
            self.assert_definition_query(parse_qs(url.query))
            return {"schema": {"link": {"resource": "https://example.invalid/schema.json"}}}
        raise AssertionError(path)

    def assert_definition_query(self, query: dict) -> None:
        assert query["sellerId"] == ["SELLER"], query  # 出品者ごとの配送パターンの一覧を得るため
        assert query["locale"] == ["ja_JP"], query

    def fetch(self, url: str) -> dict:
        self.fetched += 1
        return SCHEMA


class ShipPatternsTest(unittest.TestCase):
    def patterns(self, orders, listings):
        fake = FakeAmazon(orders, listings)
        sleeps: list[float] = []
        return ShipPatterns(fake.get, fake.fetch, "SELLER", "A1VC38T7YXB528", sleep=sleeps.append), fake, sleeps

    def test_mail_order(self) -> None:
        patterns, _, _ = self.patterns({"503-0000000-0000001": ["A", "B"]}, {"A": "mail-1", "B": "mail-1"})
        method, labels = patterns.method_for("503-0000000-0000001")
        self.assertEqual(method, MAIL_METHOD)
        self.assertEqual(labels, ["倉庫（メール便）", "倉庫（メール便）"])

    def test_legacy_default_is_parcel(self) -> None:
        patterns, _, _ = self.patterns({"503-0000000-0000001": ["A"]}, {"A": "legacy-template-id"})
        self.assertEqual(patterns.method_for("503-0000000-0000001")[0], PARCEL_METHOD)

    def test_mixed_missing_and_unknown_are_parcel(self) -> None:
        orders = {"1": ["M", "P"], "2": ["M", "GONE"], "3": ["M", "NONE"], "4": ["M", "NEW"]}
        listings = {"M": "mail-1", "P": "parcel-1", "NONE": None, "NEW": "new-uuid"}
        patterns, fake, _ = self.patterns(orders, listings)
        for order_id in orders:
            with self.subTest(order_id=order_id):
                self.assertEqual(patterns.method_for(order_id)[0], PARCEL_METHOD)
        self.assertEqual(fake.fetched, 1)  # 名前の一覧は 1 回の取込で 1 回だけ読む

    def test_listings_are_read_once_per_sku_and_orders_are_paced(self) -> None:
        patterns, fake, sleeps = self.patterns({"1": ["A"], "2": ["A"]}, {"A": "mail-1"})
        patterns.method_for("1")
        patterns.method_for("2")
        self.assertEqual(sum(1 for path in fake.paths if path.startswith("/listings/")), 1)
        self.assertIn(2.1, sleeps)  # getOrderItems は毎秒 0.5 回まで

    def test_api_failure_is_raised_to_the_caller(self) -> None:
        def broken(path: str) -> dict:
            raise SystemExit("Amazon がエラーを返しました (403): ...")

        patterns = ShipPatterns(broken, lambda url: {}, "SELLER", "A1VC38T7YXB528", sleep=lambda s: None)
        with self.assertRaises(SystemExit):
            patterns.method_for("503-0000000-0000001")


if __name__ == "__main__":
    unittest.main()
