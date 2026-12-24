"""楽天・Yahoo 注文更新の基幹の読み取り。DB には接続しない。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import rakuten_source as src  # noqa: E402
from rakuten_rules import OrderLine, Slip  # noqa: E402

CONFIG = {"driver": "ODBC Driver 17 for SQL Server", "server": "db", "database": "PandoraDB", "uid": "user1", "password": "p@ss"}


class FakeCursor:
    def __init__(self, results=None, description=None, sets=None):
        self.calls = []
        self._sets = list(sets or [])  # [(description, rows)]
        if results is not None:
            self._sets = [(description, results)]
        self.description = None
        self._rows = []

    def execute(self, sql, *params):
        self.calls.append((sql, params))
        self._advance()
        return self

    def _advance(self):
        if self._sets:
            self.description, self._rows = self._sets.pop(0)
        else:
            self.description, self._rows = None, []

    def nextset(self):
        if not self._sets:
            return False
        self._advance()
        return True

    def fetchall(self):
        return list(self._rows)


class FakeConnection:
    def __init__(self, fail=False):
        self.cursor_obj = FakeCursor()
        self.committed = False
        self.rolled_back = False
        self.fail = fail

    def cursor(self):
        if self.fail:
            cur = self.cursor_obj

            def boom(sql, *p):
                cur.calls.append((sql, p))
                if sql.startswith("INSERT"):
                    raise RuntimeError("insert failed")
            cur.execute = boom
        return self.cursor_obj

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def desc(*names):
    return [(n,) for n in names]


class ConfigTest(unittest.TestCase):
    def test_missing_keys_stop(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "pandoradb.json"
            p.write_text(json.dumps({"server": "x"}), encoding="utf-8")
            with self.assertRaises(SystemExit) as cm:
                src.load_config(p)
            self.assertIn("password", str(cm.exception))

    def test_connect_failure_hides_password(self):
        def fail(*a, **k):
            raise RuntimeError("login failed for user1 with p@ss")
        with self.assertRaises(SystemExit) as cm:
            src.connect(CONFIG, connect_fn=fail)
        self.assertNotIn("p@ss", str(cm.exception))
        self.assertNotIn("user1", str(cm.exception))

    def test_connect_is_readonly_by_default(self):
        seen = {}

        def ok(conn_str, **kw):
            seen.update(kw)
            return object()
        src.connect(CONFIG, connect_fn=ok)
        self.assertTrue(seen["readonly"])
        src.connect(CONFIG, readonly=False, connect_fn=ok)
        self.assertFalse(seen["readonly"])


class ReadTest(unittest.TestCase):
    def test_read_info(self):
        cur = FakeCursor(sets=[(None, []), (desc("客先注文番号", "出荷日", "メモ"), [("0123456789", "2026-12-14 00:00:00.000　", "発注処理　")])])
        info = src.read_info(cur, "0123456789", "300")
        self.assertEqual(info, {"ship": "2026-12-14 00:00:00.000　", "memo": "発注処理　"})
        sql, params = cur.calls[0]
        self.assertIn("TT403受注情報取得", sql)
        self.assertIn("SET NOCOUNT ON", sql)
        self.assertEqual(params, ("0123456789", "300"))

    def test_read_info_none(self):
        self.assertIsNone(src.read_info(FakeCursor(results=[], description=desc("客先注文番号")), "x", "300"))
        self.assertIsNone(src.read_info(FakeCursor(), "x", "300"))

    def test_read_slips(self):
        rows = [
            ("123456789012", "1001", datetime(2026, 12, 15), 0),
            ("", "1001", None, 0),
        ]
        cur = FakeCursor(results=rows, description=desc("伝票番号", "楽天配送会社CD", "出荷日", "運送便フラグ"))
        slips = src.read_slips(cur, "0123456789", "45009", date(2026, 11, 15), date(2026, 12, 15))
        self.assertEqual(slips, [Slip("123456789012", "1001", date(2026, 12, 15), 0)])
        sql, params = cur.calls[0]
        self.assertIn("TT400運送便番号取得_発送日指定", sql)
        self.assertEqual(params[:2], ("0123456789", "45009"))
        self.assertEqual(params[2], datetime(2026, 11, 15, 0, 0))
        self.assertEqual(params[3], datetime(2026, 12, 15, 23, 59, 59))

    def test_multi_warehouse_uses_customer_cd(self):
        cur = FakeCursor(results=[(1,), (2,)], description=desc("倉庫CD"))
        self.assertTrue(src.is_multi_warehouse(cur, "0123456789", "45009"))
        sql, params = cur.calls[0]
        self.assertNotIn("300", sql)
        self.assertEqual(params, ("45009", "0123456789", "45009", "0123456789"))
        self.assertFalse(src.is_multi_warehouse(FakeCursor(results=[(1,)], description=desc("倉庫CD")), "x", "300"))

    def test_order_dates(self):
        cur = FakeCursor(results=[(datetime(2026, 12, 12),), (None,)], description=desc("受注日"))
        self.assertEqual(src.read_order_dates(cur, "0123456789", "300"), [date(2026, 12, 12)])
        self.assertEqual(cur.calls[0][1], ("300", "0123456789"))


class Tt200Test(unittest.TestCase):
    def test_delete_then_insert_and_commit(self):
        conn = FakeConnection()
        src.write_tt200(conn, "210619-20261214-0123456789", datetime(2026, 12, 15, 9, 0))
        calls = conn.cursor_obj.calls
        self.assertTrue(calls[0][0].startswith("DELETE"))
        self.assertEqual(calls[0][1], ("210619-20261214-0123456789",))
        self.assertTrue(calls[1][0].startswith("INSERT"))
        self.assertEqual(calls[1][1], ("210619-20261214-0123456789", datetime(2026, 12, 15, 9, 0)))
        self.assertTrue(conn.committed)

    def test_rollback_on_failure(self):
        conn = FakeConnection(fail=True)
        with self.assertRaises(RuntimeError):
            src.write_tt200(conn, "x", datetime(2026, 12, 15))
        self.assertTrue(conn.rolled_back)
        self.assertFalse(conn.committed)


class LinesTest(unittest.TestCase):
    def test_read_lines(self):
        cur = FakeCursor(
            [(10, datetime(2026, 12, 20), 2, 0, 0, 0, 1, 2), (11, None, None, None, None, None, None, None)],
            desc("受注番号", "出荷日", "仕入数", "在庫引当数", "入庫予定数", "欠品数", "担当CHK", "納品CHK"))
        lines = src.read_lines(cur, "0123456789", "45009")
        self.assertEqual(lines[0], OrderLine(10, date(2026, 12, 20), 2, 0, 0, 0, True, False))
        self.assertEqual(lines[1], OrderLine(11, None))
        self.assertEqual(cur.calls[0][1], ("45009", "0123456789"))
        self.assertIn("LEFT JOIN", cur.calls[0][0])


if __name__ == "__main__":
    unittest.main()
