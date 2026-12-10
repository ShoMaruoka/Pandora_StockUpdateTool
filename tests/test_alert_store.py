"""卸在庫チェックの SQLite。一時フォルダの DB で確かめる。"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import alert_store  # noqa: E402
from alert_publish import json_safe  # noqa: E402
from alert_rules import evaluate, stock_item  # noqa: E402
from alert_store import load_history, load_sales, sales_dates, save_failure, save_run  # noqa: E402


def item(code: str, g, h=0) -> dict:
    return stock_item(code=code, jan="J" + code, name="商品", spec="", supplier="仕入先", g=g, h=h, i=0, j=0)


def orders(sku: str, start: int, end: int, q: int = 1) -> list[dict]:
    return [{"sku": sku, "name": "商品", "date": f"2026-12-{d:02d}", "q": q} for d in range(start, end + 1)]


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "data" / "alert.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def save(self, *, day="2026-12-09", stock=None, sales=None, backlog=None, sales_start="2026-12-02", today=None) -> int:
        stock = stock or {"100001": item("100001", 0), "100002": item("100002", 4, 5)}
        sales = orders("100001", 2, 8) + orders("100002x2", 2, 8) + orders("999999", 2, 8) if sales is None else sales
        end = (__import__("alert_rules").date_shift(day, -1))
        result = evaluate(stock, sales, end=end, days=7, target=7, share=50, stock_date=day, history=[], min_date="2026-12-01", max_date=end, today=day)
        return save_run(
            self.db, started_at=day + "T07:30:00+09:00", finished_at=day + "T07:31:00+09:00", today=today or day,
            params={"days": 7}, source="api", result=result, stock=stock, backlog=backlog or {}, orders=sales,
            sales_start=sales_start, counts={"alerts": len(result["alerts"])}, fetched_at=day + "T07:30:00+09:00",
        )

    def rows(self, sql: str, params=()):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(sql, params).fetchall()

    def test_creates_tables_and_records_run(self) -> None:
        run_id = self.save()
        (run,) = self.rows("SELECT stock_date, start_date, end_date, rule_version, source, status, params FROM run WHERE run_id = ?", (run_id,))
        self.assertEqual(run[:6], ("2026-12-09", "2026-12-02", "2026-12-08", "1", "api", "成功"))
        self.assertEqual(json.loads(run[6]), {"days": 7})
        results = self.rows("SELECT webcd, status FROM alert_result WHERE run_id = ? ORDER BY webcd", (run_id,))
        self.assertEqual(results, [("100001", "欠品"), ("100002", "緊急")])

    def test_rerun_same_stock_date_replaces_stock(self) -> None:  # T15
        self.save()
        self.save(stock={"100001": item("100001", 7)})
        self.assertEqual(self.rows("SELECT webcd, total FROM stock_snapshot"), [("100001", 7)])

    def test_refetching_sales_does_not_double(self) -> None:  # T20
        self.save()
        self.save()
        self.assertEqual(self.rows("SELECT SUM(qty) FROM sales_daily WHERE sku = '100001'"), [(7,)])
        self.assertEqual(self.rows("SELECT webcd, qty, units FROM sales_daily WHERE sku = '100002x2' AND sale_date = '2026-12-02'"), [("100002", 1, 2)])
        self.assertEqual(self.rows("SELECT webcd, units FROM sales_daily WHERE sku = '999999' LIMIT 1"), [(None, None)])
        # 一部の日だけ取り直すと、その日だけが置き換わる
        self.save(sales=orders("100001", 7, 8, q=3), sales_start="2026-12-07")
        self.assertEqual(self.rows("SELECT SUM(qty) FROM sales_daily WHERE sku = '100001'"), [(11,)])
        self.assertEqual(len(load_sales(self.db, "2026-12-02", "2026-12-08")), 17)  # 12/2〜12/6 は 3 SKU × 5 日、12/7・12/8 は取り直した 2 行

    def test_failure_in_the_middle_leaves_nothing(self) -> None:
        self.save()
        with mock.patch.object(alert_store, "_replace_sales", side_effect=RuntimeError("途中で失敗")):
            with self.assertRaises(RuntimeError):
                self.save(stock={"100001": item("100001", 99)})
        self.assertEqual(self.rows("SELECT total FROM stock_snapshot WHERE webcd = '100001'"), [(0,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM run"), [(1,)])

    def test_old_rows_are_pruned(self) -> None:
        self.save(day="2026-09-01", sales=orders("100001", 1, 1), sales_start="2026-08-25")
        self.save(today="2026-12-09")
        self.assertEqual(self.rows("SELECT DISTINCT stock_date FROM stock_snapshot"), [("2026-12-09",)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM run"), [(1,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM alert_result WHERE run_id = 1"), [(0,)])

    def test_backlog_rows_by_warehouse(self) -> None:
        self.save(backlog={"100002": {"qty": {"g": 3, "h": None}, "due": {"g": "2026-12-11", "i": "2026-12-20"}}})
        self.assertEqual(
            self.rows("SELECT webcd, warehouse_cd, qty, due_date FROM order_backlog ORDER BY warehouse_cd"),
            [("100002", 120, 3, "2026-12-11"), ("100002", 400, None, None), ("100002", 405, 0, "2026-12-20")],
        )

    def test_history_for_trends(self) -> None:
        self.assertEqual(load_history(self.db, "2026-12-09"), [])
        self.save(day="2026-12-07")
        self.save(day="2026-12-08", stock={"100001": item("100001", None)})
        self.save(day="2026-12-09")
        history = load_history(self.db, "2026-12-09")
        self.assertEqual([h["date"] for h in history], ["2026-12-07", "2026-12-08"])
        self.assertEqual(history[0]["stock"], {"100001": 0, "100002": 9})
        self.assertEqual(history[1]["stock"], {"100001": None})

    def test_sales_dates_and_failure_run(self) -> None:
        self.save()
        self.assertEqual(sales_dates(self.db, "2026-12-01", "2026-12-08"), {f"2026-12-0{d}" for d in range(2, 9)})
        save_failure(self.db, started_at="2026-12-10T07:30", finished_at="2026-12-10T07:31", params={}, source="api", error="Amazon がエラーを返しました")
        self.assertEqual(self.rows("SELECT status, error, stock_date FROM run WHERE run_id = 2"), [("失敗", "Amazon がエラーを返しました", None)])

    def test_values_json_cannot_hold_are_converted(self) -> None:
        cleaned = json_safe({"a": float("inf"), "b": float("nan"), "c": {"x", "y"}, "d": [float("-inf")]})
        self.assertEqual(json.loads(json.dumps(cleaned, allow_nan=False)), {"a": "Infinity", "b": None, "c": ["x", "y"], "d": ["-Infinity"]})

if __name__ == "__main__":
    unittest.main()
