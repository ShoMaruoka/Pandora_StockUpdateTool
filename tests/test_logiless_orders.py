"""ロジレスの受注取得。API へは接続しない。"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from logiless_orders import DOCUMENT_STATUSES, check_orders, code_path, fetch_orders, fetch_orders_by_code, orders_path  # noqa: E402

SINCE = datetime(2026, 11, 29, 16, 30, 0)
UNTIL = datetime(2026, 12, 2, 16, 30, 0)
FAR = 1_800_000_000


def order(code: str, status: str = "WaitingForAllocation") -> dict:
    return {"code": code, "document_status": status}


class OrdersPathTest(unittest.TestCase):
    def test_statuses_are_payment_and_allocation_only(self) -> None:
        # キャンセルは外す（2026-12-02 決定）。ロジレスは知らない値でも 0 件を返すので、値を固定する。
        self.assertEqual(DOCUMENT_STATUSES, ("WaitingForPayment", "WaitingForAllocation"))

    def test_query(self) -> None:
        query = parse_qs(urlparse(orders_path(2, SINCE, UNTIL)).query)
        self.assertEqual(query["document_status"], ["WaitingForPayment,WaitingForAllocation"])
        # ロジレスへの登録日時で区切る（受注日時はロジレスに届くまで最大 21 分遅れる）
        self.assertEqual(query["created_at_from"], ["2026-11-29 16:30:00"])
        self.assertEqual(query["created_at_to"], ["2026-12-02 16:30:00"])
        self.assertNotIn("ordered_at_from", query)
        self.assertEqual(query["limit"], ["500"])
        self.assertEqual(query["page"], ["2"])


class FetchOrdersTest(unittest.TestCase):
    def test_pages_until_total_and_waits_between_pages(self) -> None:
        pages = {1: [order("a"), order("b")], 2: [order("c")]}
        calls, sleeps = [], []

        def api_get(store: dict, path: str) -> dict:
            page = int(parse_qs(urlparse(path).query)["page"][0])
            calls.append(page)
            return {"total_count": 3, "data": pages[page]}

        got = fetch_orders({"expires_at": FAR * 2}, api_get, lambda s: None, since=SINCE, until=UNTIL, now=FAR, sleep=sleeps.append)
        self.assertEqual([o["code"] for o in got], ["a", "b", "c"])
        self.assertEqual(calls, [1, 2])
        self.assertEqual(len(sleeps), 1)

    def test_count_mismatch_fails(self) -> None:
        with self.assertRaises(ValueError):
            check_orders([order("a")], 2)

    def test_duplicate_code_fails(self) -> None:
        with self.assertRaises(ValueError):
            check_orders([order("a"), order("a")], 2)

    def test_unexpected_status_fails(self) -> None:
        with self.assertRaises(ValueError):
            check_orders([order("a", "Cancel")], 1)

    def test_empty_is_fine(self) -> None:
        self.assertEqual(check_orders([], 0), [])


class FetchByCodeTest(unittest.TestCase):
    def test_query_has_only_the_code(self) -> None:
        # 住所待ちで保留した受注は、登録日時の範囲や伝票ステータスに関係なく受注コードで読み直す
        query = parse_qs(urlparse(code_path("503-8007641-1234250")).query)
        self.assertEqual(query["code"], ["503-8007641-1234250"])
        self.assertNotIn("document_status", query)
        self.assertNotIn("created_at_from", query)

    def test_one_request_per_code_and_only_exact_matches(self) -> None:
        data = {
            "a": [order("a", "WaitingForShipment"), order("a-2")],
            "b": [],
        }
        calls, sleeps = [], []

        def api_get(store: dict, path: str) -> dict:
            code = parse_qs(urlparse(path).query)["code"][0]
            calls.append(code)
            return {"total_count": len(data[code]), "data": data[code]}

        got = fetch_orders_by_code({"expires_at": FAR * 2}, api_get, lambda s: None, ["a", "b"], now=FAR, sleep=sleeps.append)
        self.assertEqual(list(got), ["a"])  # 見つからない受注は返さない
        self.assertEqual(got["a"]["document_status"], "WaitingForShipment")
        self.assertEqual(calls, ["a", "b"])
        self.assertEqual(len(sleeps), 1)

    def test_nothing_to_fetch(self) -> None:
        self.assertEqual(fetch_orders_by_code({"expires_at": FAR * 2}, None, None, [], now=FAR), {})


if __name__ == "__main__":
    unittest.main()
