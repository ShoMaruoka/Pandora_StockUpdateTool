"""卸在庫チェックの Amazon の販売。Amazon へは接続せず、本文の解析と期間の区切りを確かめる。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import amazon_sales  # noqa: E402
from amazon_sales import COLUMNS, ReportError, parse_orders, request_body, windows  # noqa: E402

HEAD = "\t".join(["amazon-order-id", "merchant-order-id", "purchase-date", "last-updated-date", "order-status", "fulfillment-channel", "sales-channel", "product-name", "sku", "asin", "item-status", "quantity", "ship-city", "ship-postal-code"])


def line(order="503-1", date="2026-12-02T03:00:00+00:00", status="Shipped", channel="Merchant", sku="100001", item="Shipped", qty="1", city="市"):
    return "\t".join([order, "", date, date, status, channel, "Amazon.co.jp", "商品", sku, "B000", item, qty, city, "100-0001"])


def body(*lines: str) -> str:
    return "\n".join([HEAD, *lines]) + "\n"


class ParseTest(unittest.TestCase):
    def test_merchant_rows_become_sales(self) -> None:
        result = parse_orders(body(line(qty="2"), line(order="503-2", channel="Amazon")), "2026-12-02", "2026-12-08")
        self.assertEqual(result["rows"], [{"sku": "100001", "name": "商品", "date": "2026-12-02", "q": 2}])
        self.assertEqual(result["counts"]["other_channel"], 1)

    def test_cancelled_orders_and_items_are_excluded(self) -> None:
        result = parse_orders(
            body(line(order="1", status="Cancelled"), line(order="2", item="Cancelled"), line(order="3", qty="0"), line(order="4", status="Pending", item="Unshipped")),
            "2026-12-02",
            "2026-12-08",
        )
        self.assertEqual([r["q"] for r in result["rows"]], [1])
        self.assertEqual(result["counts"]["cancelled"], 3)

    def test_same_order_same_sku_counts_once(self) -> None:  # T11
        result = parse_orders(body(line(qty="2"), line(qty="2"), line(sku="100002")), "2026-12-02", "2026-12-08")
        self.assertEqual([(r["sku"], r["q"]) for r in result["rows"]], [("100001", 2), ("100002", 1)])
        self.assertEqual(result["counts"]["duplicate"], 1)

    def test_japan_date_boundaries(self) -> None:  # T12
        rows = parse_orders(
            body(
                line(order="1", date="2026-12-01T14:59:59+00:00"),  # JST 12/1 23:59:59
                line(order="2", date="2026-12-01T15:00:00+00:00"),  # JST 12/2 0:00
                line(order="3", date="2026-12-08T14:59:59+00:00"),  # JST 12/8 23:59:59
                line(order="4", date="2026-12-08T15:00:00+00:00"),  # JST 12/9 0:00
            ),
            "2026-12-02",
            "2026-12-08",
        )
        self.assertEqual([r["date"] for r in rows["rows"]], ["2026-12-02", "2026-12-08"])
        self.assertEqual(rows["counts"]["outside"], 2)

    def test_missing_column_fails_instead_of_empty(self) -> None:
        with self.assertRaises(ReportError):
            parse_orders("amazon-order-id\tsku\n1\t100001\n", "2026-12-02", "2026-12-08")
        with self.assertRaises(ReportError):
            parse_orders(body(line(qty="x")), "2026-12-02", "2026-12-08")

    def test_address_columns_are_not_read(self) -> None:
        for key in COLUMNS:
            self.assertNotIn("ship", key)
            self.assertNotIn("buyer", key)
        result = parse_orders(body(line(city="個人の市")), "2026-12-02", "2026-12-08")
        self.assertNotIn("個人の市", repr(result))


class WindowTest(unittest.TestCase):
    def test_windows_never_exceed_thirty_days(self) -> None:
        self.assertEqual(windows("2026-12-02", "2026-12-08"), [("2026-12-02", "2026-12-08")])
        parts = windows("2026-09-10", "2026-12-08")
        self.assertEqual(parts[0], ("2026-09-10", "2026-10-09"))
        self.assertEqual(parts[-1][1], "2026-12-08")
        self.assertEqual(len(parts), 3)
        with self.assertRaises(ValueError):
            windows("2026-12-08", "2026-12-02")

    def test_request_covers_whole_japan_days(self) -> None:
        sent = request_body("2026-12-02", "2026-12-08", "A1VC38T7YXB528")
        self.assertEqual((sent["dataStartTime"], sent["dataEndTime"]), ("2026-12-02T00:00:00+09:00", "2026-12-08T23:59:59+09:00"))
        self.assertEqual(sent["reportType"], "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL")


class FetchTest(unittest.TestCase):
    def fetch(self, statuses: list[dict]):
        al = mock.MagicMock()
        al.MARKETPLACE_ID = "A1VC38T7YXB528"
        al._sp_json.return_value = {"reportId": "R1"}
        al._sp_get.side_effect = [*statuses, {"url": "https://example.invalid/doc"}]
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = body(line()).encode("utf-8")
        with mock.patch.dict(sys.modules, {"amazon_listings": al}), mock.patch.object(amazon_sales, "urlopen", return_value=response):
            return amazon_sales.fetch_orders("2026-12-02", "2026-12-08", poll_seconds=0, sleep=lambda _: None)

    def test_done_report_is_parsed(self) -> None:
        result = self.fetch([{"processingStatus": "IN_PROGRESS"}, {"processingStatus": "DONE", "reportDocumentId": "D1"}])
        self.assertEqual(len(result["rows"]), 1)

    def test_fatal_or_cancelled_report_fails(self) -> None:
        for state in ("FATAL", "CANCELLED"):
            with self.assertRaises(ReportError, msg=state):
                self.fetch([{"processingStatus": state}])

    def test_timeout_fails(self) -> None:
        with mock.patch.object(amazon_sales, "POLL_LIMIT", 2), self.assertRaises(ReportError):
            self.fetch([{"processingStatus": "IN_PROGRESS"}, {"processingStatus": "IN_PROGRESS"}])


if __name__ == "__main__":
    unittest.main()
