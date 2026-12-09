"""卸在庫チェックの販売管理の読み取り。接続はせず、偽のカーソルで SQL と変換だけを確かめる。"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from alert_rules import add_order_status, evaluate  # noqa: E402
from alert_stock import (  # noqa: E402
    BACKLOG_SQL,
    CHUNK,
    DUE_SQL,
    DUPLICATE_REASON,
    STOCK_SQL,
    read_backlog,
    read_stock,
    rows_to_alert_stock,
)


class FakeCursor:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, list(params or [])))

    def fetchall(self):
        return self.answers.pop(0)


def view_row(product="4900000000001", webcd="123456", name="商品", g=1, h=2, i=0, j=0):
    return (product, webcd, name, "規格", 10, "(株)仕入先", g, h, i, j)


class SqlTest(unittest.TestCase):
    def test_every_statement_is_select_only(self) -> None:
        for sql in (STOCK_SQL, BACKLOG_SQL, DUE_SQL):
            statement = " ".join(sql.split()).upper()
            self.assertTrue(statement.startswith("SELECT "), sql)
            for word in ("INSERT", "UPDATE", "DELETE", "MERGE", "ALTER", "DROP", "EXEC", "TRUNCATE"):
                self.assertNotIn(word, statement)

    def test_due_sql_reads_only_open_lines(self) -> None:
        statement = " ".join(DUE_SQL.split())
        self.assertIn("仕入完了FLG = 0", statement)
        self.assertIn("発注数量 > m.仕入数量", statement)


class StockTest(unittest.TestCase):
    def test_view_rows_become_stock_items(self) -> None:
        stock, issues = rows_to_alert_stock([view_row(g=Decimal(3), h=4, i=50, j=60)])
        g = stock["123456"]
        self.assertEqual((g["jan"], g["g"], g["h"], g["stock"], g["supplier"]), ("4900000000001", 3, 4, 7, "(株)仕入先"))
        self.assertEqual(issues, {})

    def test_null_and_negative_are_unknown_not_zero(self) -> None:
        stock, _ = rows_to_alert_stock([view_row(webcd="1", g=None), view_row(product="2", webcd="2", h=-3), view_row(product="3", webcd="3", g=0, h=0)])
        self.assertIsNone(stock["1"]["stock"])
        self.assertIsNone(stock["2"]["stock"])
        self.assertEqual(stock["3"]["stock"], 0)

    def test_special_item_uses_all_four_warehouses(self) -> None:
        stock, _ = rows_to_alert_stock([view_row(name="スワレル", g=1, h=5, i=3, j=7)])
        self.assertEqual(stock["123456"]["stock"], 16)

    def test_duplicate_webcd_becomes_unknown_without_stopping(self) -> None:
        stock, issues = rows_to_alert_stock([view_row(), view_row(product="4900000000002"), view_row(product="3", webcd="222222")])
        self.assertIsNone(stock["123456"]["stock"])
        self.assertEqual(stock["123456"]["jan"], "4900000000001")
        self.assertEqual(issues, {"123456": DUPLICATE_REASON})
        self.assertEqual(stock["222222"]["stock"], 3)

    def test_blank_webcd_is_skipped(self) -> None:
        stock, _ = rows_to_alert_stock([view_row(webcd=None), view_row(webcd=" ")])
        self.assertEqual(stock, {})

    def test_read_stock_only_regular_items(self) -> None:
        cursor = FakeCursor([[view_row()]])
        stock, _ = read_stock(cursor)
        self.assertEqual(list(stock), ["123456"])
        self.assertEqual([sql for sql, _ in cursor.calls], [STOCK_SQL])
        self.assertIn("定番在庫 = 1", " ".join(STOCK_SQL.split()))


class BacklogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.stock, _ = rows_to_alert_stock([view_row(product="P1", webcd="100001"), view_row(product="P2", webcd="100002"), view_row(product="P3", webcd="100003")])

    def test_backlog_and_due_by_warehouse(self) -> None:
        cursor = FakeCursor(
            [
                [("P1", 120, 5), ("P1", 400, 0), ("P2", 405, -1), ("P2", 110, None)],
                [("P1", 120, datetime(2026, 12, 12)), ("P1", 400, None)],
            ]
        )
        backlog = read_backlog(cursor, self.stock, ["100001", "100002", "999999"])
        self.assertEqual(backlog["100001"], {"qty": {"g": 5, "h": 0}, "due": {"g": "2026-12-12"}})
        self.assertEqual(backlog["100002"]["qty"], {"i": None, "j": None})
        self.assertNotIn("999999", backlog)
        sql, params = cursor.calls[0]
        self.assertEqual(params, ["P1", "P2"])
        self.assertEqual(sql, BACKLOG_SQL.format(marks="?,?"))

    def test_products_are_sent_in_chunks(self) -> None:
        rows = [view_row(product=f"P{n:05d}", webcd=str(n)) for n in range(CHUNK + 5)]
        stock, _ = rows_to_alert_stock(rows)
        cursor = FakeCursor([[], [], [], []])
        read_backlog(cursor, stock, list(stock))
        self.assertEqual([len(params) for _, params in cursor.calls], [CHUNK, CHUNK, 5, 5])

    def test_backlog_feeds_order_status(self) -> None:
        stock, _ = rows_to_alert_stock([view_row(product="P1", webcd="100001", g=4, h=5)])
        orders = [{"sku": "100001", "name": "商品", "date": f"2026-12-0{d}", "q": 2} for d in range(2, 9)]
        result = evaluate(stock, orders, end="2026-12-08", days=7, target=7, share=50, stock_date="2026-12-09", history=[], min_date="2026-12-02", max_date="2026-12-08", today="2026-12-09")
        cursor = FakeCursor([[("P1", 120, 6)], [("P1", 120, datetime(2026, 12, 11))]])
        add_order_status(result, read_backlog(cursor, stock, ["100001"]), "2026-12-09")
        g = result["all"][0]
        self.assertEqual((g["status"], g["orderStatus"], g["backlog"], g["dueDate"]), ("緊急", "入荷待ち", 6, "2026-12-11"))


if __name__ == "__main__":
    unittest.main()
