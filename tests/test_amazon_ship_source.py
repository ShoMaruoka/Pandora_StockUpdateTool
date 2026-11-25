"""Amazon 出荷通知の基幹の読み取り。SQL Server には接続しない。"""
from __future__ import annotations

import re
import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from ship_rules import BaseLine  # noqa: E402
from ship_source import (  # noqa: E402
    CUSTOMER_CD,
    read_existing_ids,
    read_planned_sources,
    read_source_lines,
    read_targets,
    read_warehouse_codes,
)


class FakeCursor:
    """execute の SQL と引数を覚え、決めた順に結果を返す。"""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def execute(self, sql, *params):
        self.calls.append((sql, params))
        return self

    def fetchall(self):
        return self.results.pop(0)


def only_select(test: unittest.TestCase, cursor: FakeCursor) -> None:
    for sql, _ in cursor.calls:
        body = re.sub(r"\s+", " ", sql).strip().upper()
        test.assertTrue(body.startswith("SELECT"), sql)
        for word in ("INSERT", "UPDATE ", "DELETE", "MERGE", "EXEC", "DROP", "ALTER", "CREATE"):
            test.assertNotIn(word, body)


class TargetsTest(unittest.TestCase):
    def test_rows_to_dict(self):
        since = datetime(2026, 11, 18, 13, 0)
        cursor = FakeCursor([
            (36242520, 1234567, "a-250-7969256-0795831", 2, "佐川急便", "3604-1234-4454 ",
             datetime(2026, 11, 20), datetime(2026, 11, 20, 18, 9), 120, None, 4),
            (36242600, 1234568, "a-250-0000000-0000000", 9, None, "1", None, None, None, 5001, 2),
        ])
        rows = read_targets(cursor, since)
        self.assertEqual(rows[0], {
            "id": 36242520,
            "order_no": 1234567,
            "remark": "a-250-7969256-0795831",
            "carrier_cd": 2,
            "carrier_name": "佐川急便",
            "tracking": "3604-1234-4454 ",
            "ship_date": datetime(2026, 11, 20),
            "updated": datetime(2026, 11, 20, 18, 9),
            "kubun": 120,
            "supplier_cd": None,
            "order_carrier_cd": 4,
        })
        self.assertEqual((rows[1]["kubun"], rows[1]["supplier_cd"]), (None, 5001))
        sql, params = cursor.calls[0]
        self.assertEqual(params, (CUSTOMER_CD, since))
        self.assertIn("LIKE 'a-%'", sql)
        only_select(self, cursor)


class WarehouseCodesTest(unittest.TestCase):
    def test_codes(self):
        cursor = FakeCursor([(120,), (400,), (180,)])
        self.assertEqual(read_warehouse_codes(cursor), {120, 400, 180})
        only_select(self, cursor)


class ExistingIdsTest(unittest.TestCase):
    def test_returns_ids_still_in_base(self):
        cursor = FakeCursor([(36256644,)])
        self.assertEqual(read_existing_ids(cursor, [36256644, 36257485]), {36256644})
        self.assertEqual(cursor.calls[0][1], (36256644, 36257485))
        only_select(self, cursor)

    def test_empty(self):
        cursor = FakeCursor()
        self.assertEqual(read_existing_ids(cursor, []), set())
        self.assertEqual(cursor.calls, [])


class PlannedSourcesTest(unittest.TestCase):
    def test_sources_per_order(self):
        cursor = FakeCursor(
            [(1, 120, 2), (1, 400, 0), (2, 120, 1)],  # T820引当: 受注番号, 倉庫CD, 数量の合計
            [(1, 5001)],  # T620発注（直送）: 受注番号, 仕入先CD
        )
        sources = read_planned_sources(cursor, [1, 2, 3])
        self.assertEqual(sources, {
            1: {("warehouse", 120), ("direct", 5001)},
            2: {("warehouse", 120)},
            3: set(),
        })
        for _, params in cursor.calls:
            self.assertEqual(params, (1, 2, 3))
        only_select(self, cursor)

    def test_empty_orders_do_not_query(self):
        cursor = FakeCursor()
        self.assertEqual(read_planned_sources(cursor, []), {})
        self.assertEqual(cursor.calls, [])

    def test_many_orders_are_split(self):
        orders = list(range(1, 1201))
        cursor = FakeCursor([], [], [], [], [], [])
        sources = read_planned_sources(cursor, orders)
        self.assertEqual(len(sources), 1200)
        self.assertTrue(all(len(params) <= 500 for _, params in cursor.calls))


class SourceLinesTest(unittest.TestCase):
    def test_warehouse_and_direct_lines(self):
        cursor = FakeCursor(
            # T820引当: 倉庫CD, 行番号, 商品CD, 出荷数量, WebCD
            [(120, 1, "4901234567890", 2, 540849), (120, 2, "X1", 0, None)],
            # T621発注明細: 仕入先CD, 受注行番号, 商品CD, 発注数量, WebCD
            [(5001, 3, "4900000000001", 1, 12345), (5001, 4, None, 1, None)],
        )
        lines = read_source_lines(cursor, 1234567)
        self.assertEqual(lines, {
            ("warehouse", 120): [BaseLine(1, "4901234567890", "540849", 2), BaseLine(2, "X1", None, 0)],
            ("direct", 5001): [BaseLine(3, "4900000000001", "012345", 1), BaseLine(4, None, None, 1)],
        })
        for _, params in cursor.calls:
            self.assertEqual(params, (1234567,))
        only_select(self, cursor)


if __name__ == "__main__":
    unittest.main()
