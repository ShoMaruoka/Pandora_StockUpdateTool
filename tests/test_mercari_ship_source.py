"""メルカリ出荷通知の基幹の読み取り。偽のカーソルを使い、DB には接続しない。"""
from __future__ import annotations

import re
import sys
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import mercari_ship_source  # noqa: E402
from mercari_ship_source import TARGETS_SQL, read_targets  # noqa: E402

WRITE_WORDS = re.compile(r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|TRUNCATE|EXEC)\b", re.IGNORECASE)


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []

    def execute(self, sql, *params):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows


class ReadTargetsTest(unittest.TestCase):
    def test_rows_become_dicts(self):
        since = datetime(2026, 12, 3)
        raw = (1, 202309170, "order_2Jaah869Js", "2Jaah869JsAPmvQinBCTZJ", 3, "ﾔﾏﾄ運輸", "360412344454",
               date(2026, 12, 8), datetime(2026, 12, 8, 17), 120, None)
        cursor = FakeCursor([raw])
        [row] = read_targets(cursor, since)
        self.assertEqual(row["id"], 1)
        self.assertEqual(row["customer_no"], "order_2Jaah869Js")
        self.assertEqual(row["tw230_code"], "2Jaah869JsAPmvQinBCTZJ")
        self.assertEqual(row["kubun"], 120)
        self.assertIsNone(row["supplier_cd"])
        self.assertEqual(cursor.executed[0][1], (300, since))

    def test_sql_targets_mercari_orders_only(self):
        self.assertIn("LIKE 'order[_]%'", TARGETS_SQL)
        self.assertNotIn("a-", TARGETS_SQL)
        self.assertIn("TOP 1", TARGETS_SQL)  # TW230 の明細の行数だけ送り状が増えない

    def test_sql_is_read_only(self):
        for name in dir(mercari_ship_source):
            value = getattr(mercari_ship_source, name)
            if name.endswith("_SQL") and isinstance(value, str):
                self.assertIsNone(WRITE_WORDS.search(value), name)


if __name__ == "__main__":
    unittest.main()
