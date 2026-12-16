"""注残の警告の保存（docs/注残警告一覧_仕様.md「保存」）。一時フォルダの SQLite を使う。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from order_warnings_store import KEEP_DONE, SCHEMA, purge, save  # noqa: E402

NOW = datetime(2026, 12, 11, 9, 32, 0)
ROWS = [
    {"区分": "引当", "受注番号": "202369470", "注文番号": "503-1111111-2222222", "明細番号": "1", "WebCD": "123456", "内容": "引当が出来ませんでした。"},
    {"区分": "受注未作成", "受注番号": "", "注文番号": "503-3333333-4444444", "明細番号": "", "WebCD": "", "内容": "受注が作成出来ませんでした。"},
]


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.db = Path(self._dir.name) / "sub" / "order_warnings.db"

    def tearDown(self) -> None:
        self._dir.cleanup()

    def query(self, sql: str, *params):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(sql, params).fetchall()

    def test_schema_matches_the_api(self) -> None:
        # 表の定義は API の schema.sql が正。exe に同梱しないので、文字列で持ってずれないことを確かめる
        sql = (ROOT / "server" / "OrderWarnings.Api" / "schema.sql").read_text(encoding="utf-8")
        self.assertEqual(SCHEMA.strip(), sql.strip())

    def test_save_adds_open_rows_with_time_and_csv(self) -> None:
        self.assertEqual(save(self.db, ROWS, "SalesOrderLine-20261211093200.csv", NOW), 2)
        rows = self.query(
            "SELECT imported_at, csv_name, category, order_no, order_ref, line_no, webcd, content, status, resolved_by "
            "FROM warning ORDER BY id"
        )
        self.assertEqual(
            rows[0],
            ("2026-12-11 09:32:00", "SalesOrderLine-20261211093200.csv", "引当", "202369470", "503-1111111-2222222",
             "1", "123456", "引当が出来ませんでした。", "open", None),
        )
        self.assertEqual(rows[1][3], "")  # 受注番号なし

    def test_same_rows_twice_are_kept_once(self) -> None:
        save(self.db, ROWS, "a.csv", NOW)
        self.assertEqual(save(self.db, ROWS, "a.csv", NOW + timedelta(minutes=15)), 0)
        self.assertEqual(self.query("SELECT COUNT(*) FROM warning")[0][0], 2)

    def test_same_rows_from_another_csv_are_new_warnings(self) -> None:
        save(self.db, ROWS, "a.csv", NOW)
        self.assertEqual(save(self.db, ROWS[:1], "b.csv", NOW), 1)

    def test_missing_values_become_empty(self) -> None:
        save(self.db, [{"区分": "ネコポス倉庫", "受注番号": None, "内容": "x"}], "a.csv", NOW)
        self.assertEqual(self.query("SELECT order_no, order_ref, line_no, webcd FROM warning"), [("", "", "", "")])

    def test_database_uses_wal(self) -> None:
        save(self.db, ROWS, "a.csv", NOW)
        self.assertEqual(self.query("PRAGMA journal_mode")[0][0], "wal")

    def test_purge_removes_done_rows_older_than_half_a_year_with_events(self) -> None:
        save(self.db, ROWS, "a.csv", NOW - timedelta(days=400))
        old_done = (NOW - KEEP_DONE - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        recent_done = (NOW - KEEP_DONE + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT INTO app_user (name, is_admin, active, created_at) VALUES ('丸岡', 1, 1, '2026-01-01 00:00:00')")
            conn.execute("UPDATE warning SET status='done', resolved_by=1, resolved_at=? WHERE id=1", (old_done,))
            conn.execute("INSERT INTO warning_event (warning_id, action, user_id, at) VALUES (1, 'resolve', 1, ?)", (old_done,))
            conn.commit()
        save(self.db, [], "b.csv", NOW)  # 警告が無い回は何もしない（消さない）
        self.assertEqual(self.query("SELECT COUNT(*) FROM warning")[0][0], 2)
        save(self.db, ROWS[:1], "b.csv", NOW)
        self.assertEqual([row[0] for row in self.query("SELECT id FROM warning ORDER BY id")], [2, 3])  # 未処理の古い行は残る
        self.assertEqual(self.query("SELECT COUNT(*) FROM warning_event")[0][0], 0)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE warning SET status='done', resolved_by=1, resolved_at=? WHERE id=2", (recent_done,))
            conn.commit()
        with closing(sqlite3.connect(self.db)) as conn:
            purge(conn, NOW)
            conn.commit()
        self.assertEqual(self.query("SELECT COUNT(*) FROM warning")[0][0], 2)

    def test_rms_memo_added_to_existing_database(self) -> None:
        """No.46 の表だけがある DB を開くと rms_memo が足され、既存の行はそのまま（No.51）。"""
        old_schema = SCHEMA[: SCHEMA.index("-- 消し込みのメモを RMS")]
        self.db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(old_schema)
            conn.execute("INSERT INTO warning (imported_at, csv_name, category) VALUES ('2026-12-11 09:00:00', 'a.csv', '引当')")
            conn.commit()
        save(self.db, ROWS[:1], "b.csv", NOW)
        self.assertEqual(self.query("SELECT COUNT(*) FROM warning")[0][0], 2)
        self.assertEqual(self.query("SELECT COUNT(*) FROM rms_memo")[0][0], 0)
        with self.assertRaises(sqlite3.IntegrityError):  # status は決まった値だけ
            with closing(sqlite3.connect(self.db)) as conn:
                conn.execute("INSERT INTO rms_memo (order_ref, memo, created_at, status) VALUES ('x', 'm', 'now', 'done')")

    def test_purge_removes_finished_rms_memo_only(self) -> None:
        save(self.db, ROWS[:1], "a.csv", NOW)
        old = (NOW - KEEP_DONE - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        with closing(sqlite3.connect(self.db)) as conn:
            for status in ("pending", "sent", "error", "canceled", "skipped"):
                conn.execute("INSERT INTO rms_memo (order_ref, memo, created_at, status) VALUES ('x', 'm', ?, ?)", (old, status))
            conn.commit()
            purge(conn, NOW)
            conn.commit()
        self.assertEqual(sorted(r[0] for r in self.query("SELECT status FROM rms_memo")), ["error", "pending"])

    def test_empty_rows_do_not_touch_the_file(self) -> None:
        self.assertEqual(save(self.db, [], "a.csv", NOW), 0)
        self.assertFalse(self.db.exists())


if __name__ == "__main__":
    unittest.main()
