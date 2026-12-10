"""ネコポスの受注の引当倉庫の確認。DB へは接続しない（カーソルは偽物）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from nekopos_warehouse import ALLOWED_WAREHOUSES, CATEGORY, NEKOPOS_CARRIER, check, failure_row  # noqa: E402


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed: list[tuple] = []

    def execute(self, sql, *params):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows


SUCCESSES = [
    {"受注番号": "202369470", "注文番号": "210619-20261209-0341625648", "明細数": "2"},
    {"受注番号": "202369480", "注文番号": "503-1111111-2222222", "明細数": "1"},
]


class CheckTest(unittest.TestCase):
    def test_rule(self) -> None:
        self.assertEqual(NEKOPOS_CARRIER, 4)
        self.assertEqual(ALLOWED_WAREHOUSES, (120, 400))  # 横浜倉庫・大阪第１倉庫（2026-12-10 担当者）
        self.assertEqual(CATEGORY, "ネコポス倉庫")

    def test_query_asks_only_for_nekopos_orders_outside_allowed_warehouses(self) -> None:
        cursor = FakeCursor([])
        self.assertEqual(check(cursor, SUCCESSES), [])
        sql, params = cursor.executed[0]
        self.assertIn("運送便CD", sql)
        self.assertIn("NOT IN (120, 400)", sql)
        self.assertIn("T820引当", sql)
        self.assertEqual(params[0], NEKOPOS_CARRIER)
        self.assertEqual(sorted(params[1:]), [202369470, 202369480])

    def test_rows_become_warnings_with_order_code(self) -> None:
        cursor = FakeCursor([
            (202369480, 1, 312378, 150, "東日本配送センター", 1, 2),
            (202369480, 2, 312379, 400, "大阪第１倉庫", 2, 1),  # SQL が外すはずだが、来ても区分は出す
        ])
        rows = check(cursor, SUCCESSES)
        self.assertEqual(len(rows), 2)
        first = rows[0]
        self.assertEqual(first["区分"], "ネコポス倉庫")
        self.assertEqual(first["受注番号"], "202369480")
        self.assertEqual(first["注文番号"], "503-1111111-2222222")
        self.assertEqual(first["明細番号"], "1")
        self.assertEqual(first["WebCD"], "312378")
        self.assertIn("東日本配送センター（150）", first["内容"])
        self.assertIn("2 個", first["内容"])
        self.assertIn("横浜倉庫・大阪第１倉庫以外", first["内容"])
        self.assertIn("発注残", rows[1]["内容"])
        self.assertNotIn(",", first["内容"])  # CSV の列がずれない

    def test_missing_names_and_webcd(self) -> None:
        rows = check(FakeCursor([(202369470, 3, None, 999, None, 1, 1)]), SUCCESSES)
        self.assertEqual(rows[0]["WebCD"], "")
        self.assertIn("（999）", rows[0]["内容"])

    def test_nothing_to_check(self) -> None:
        cursor = FakeCursor([])
        self.assertEqual(check(cursor, []), [])
        self.assertEqual(cursor.executed, [])

    def test_failure_row(self) -> None:
        row = failure_row(RuntimeError("接続が切れました"))
        self.assertEqual(row["区分"], "ネコポス倉庫")
        self.assertIn("確かめられませんでした", row["内容"])
        self.assertIn("RuntimeError", row["内容"])


if __name__ == "__main__":
    unittest.main()
