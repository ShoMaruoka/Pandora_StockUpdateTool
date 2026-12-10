"""7／14／30 日の販売比較（Task C9）。v2.0 23.2・受入 C21。"""
from __future__ import annotations

import contextlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import alert_store  # noqa: E402
from alert_rules import date_shift  # noqa: E402
from sales_summary import WINDOWS, load, summarize  # noqa: E402

END = "2026-12-09"
STOCK = {"100001": {"jan": "4900000000001", "g": 1, "h": 0, "i": 0, "j": 0, "stock": 1}}


def order(day: str, sku: str = "100001", q: int = 1, name: str = "商品A") -> dict:
    return {"sku": sku, "name": name, "date": day, "q": q}


def days_back(n: int) -> list[str]:
    return [date_shift(END, -i) for i in range(n)]


class SummarizeTest(unittest.TestCase):
    def test_windows_share_the_same_end_day(self) -> None:
        sales = [order(d) for d in days_back(30)] + [order(END, "200002", 3, "商品B")]
        result = summarize(sales, set(days_back(30)), END)
        self.assertEqual(result["end"], END)
        self.assertEqual([(w["days"], w["start"], w["covered"], w["complete"]) for w in result["windows"]],
                         [(7, "2026-12-03", 7, True), (14, "2026-11-26", 14, True), (30, "2026-11-10", 30, True)])
        a = next(i for i in result["items"] if i["sku"] == "100001")
        self.assertEqual((a["qty"], a["perDay"]), ([7, 14, 30], [1.0, 1.0, 1.0]))
        b = next(i for i in result["items"] if i["sku"] == "200002")
        self.assertEqual((b["qty"], b["perDay"]), ([3, 3, 3], [0.43, 0.21, 0.1]))

    def test_short_coverage_is_not_zero(self) -> None:  # C21 期間不足
        covered = set(days_back(10))
        result = summarize([order(d) for d in days_back(10)], covered, END)
        self.assertEqual([w["complete"] for w in result["windows"]], [True, False, False])
        self.assertEqual([w["covered"] for w in result["windows"]], [7, 10, 10])
        item = result["items"][0]
        self.assertEqual((item["qty"], item["perDay"]), ([7, None, None], [1.0, None, None]))

    def test_day_without_data_differs_from_day_without_sales(self) -> None:
        covered = set(days_back(7)) - {"2026-12-05"}
        result = summarize([order("2026-12-08")], covered, END)
        self.assertFalse(result["windows"][0]["complete"])
        self.assertEqual(result["windows"][0]["missing"], ["2026-12-05"])
        full = summarize([order("2026-12-08")], set(days_back(30)), END)
        self.assertEqual(full["items"][0]["qty"], [1, 1, 1])  # 販売 0 の日は 0 として数える

    def test_orders_outside_window_are_ignored(self) -> None:
        result = summarize([order(date_shift(END, -30)), order(date_shift(END, 1))], set(days_back(30)), END)
        self.assertEqual(result["items"], [])

    def test_constants(self) -> None:
        self.assertEqual(WINDOWS, (7, 14, 30))


class LoadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "alert.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def save(self, start: str, end: str, orders: list[dict], today: str = "2026-12-10") -> None:
        result = {"stockDate": today, "start": start, "end": end, "alerts": []}
        alert_store.save_run(self.db, started_at=today + "T07:00:00+09:00", finished_at=today + "T07:01:00+09:00", today=today,
                             params={}, source="api", result=result, stock=STOCK, backlog={}, orders=orders,
                             sales_start=start, counts={}, fetched_at=today + "T07:00:00+09:00")

    def test_refetch_does_not_double(self) -> None:  # C21 重複取込
        orders = [order(d, q=2) for d in days_back(14)]
        self.save(date_shift(END, -13), END, orders)
        self.save(date_shift(END, -13), END, orders)
        result = load(self.db, END)
        self.assertEqual(result["items"][0]["qty"][:2], [14, 28])
        self.assertEqual([w["complete"] for w in result["windows"]], [True, True, False])

    def test_fetched_days_without_orders_count_as_covered(self) -> None:
        self.save(date_shift(END, -29), END, [order(END)])
        result = load(self.db, END)
        self.assertTrue(all(w["complete"] for w in result["windows"]))
        self.assertEqual(result["items"][0]["qty"], [1, 1, 1])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sales_coverage").fetchone(), (30,))

    def test_days_saved_before_coverage_table_still_count(self) -> None:
        self.save(date_shift(END, -6), END, [order(d) for d in days_back(7)])
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM sales_coverage")  # 第 1 次開発の DB（記録が無い）
        result = load(self.db, END)
        self.assertTrue(result["windows"][0]["complete"])
        self.assertEqual(result["items"][0]["qty"][0], 7)

    def test_missing_database(self) -> None:
        result = load(self.db, END)
        self.assertEqual(result["items"], [])
        self.assertEqual([w["covered"] for w in result["windows"]], [0, 0, 0])


if __name__ == "__main__":
    unittest.main()
