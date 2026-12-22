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

from order_warnings_store import ADDED_COLUMNS, KEEP_DONE, SCHEMA, auto_resolve, connect, open_rows, purge, save, save_run  # noqa: E402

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

    def test_supplier_and_shortage_are_saved(self) -> None:
        extra = {"仕入先CD": "123", "仕入先名": "見本商事", "受付時間": "12：00　翌営業日", "不足数": 2}
        save(self.db, [{**ROWS[0], **extra}, ROWS[1]], "a.csv", NOW)
        self.assertEqual(
            self.query("SELECT supplier_cd, supplier_name, cutoff, shortage FROM warning ORDER BY id"),
            [("123", "見本商事", "12：00　翌営業日", 2), (None, None, None, None)],
        )

    def test_columns_added_to_existing_database(self) -> None:
        """No.51 までの DB を開くと、列と import_run が足され、行・ユーザー・履歴・送る待ちはそのまま（No.57）。"""
        old = SCHEMA[: SCHEMA.index("-- 取り込んだ回ごとの件数")]
        start = old.index("    -- 発注の目安")
        old = old[:start] + old[old.index("    UNIQUE (csv_name"):]
        self.assertNotIn("supplier", old)
        self.db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(old)
            conn.execute("INSERT INTO app_user (name, created_at) VALUES ('見本', 'x')")
            conn.execute("INSERT INTO warning (imported_at, csv_name, category) VALUES ('2026-12-11 09:00:00', 'a.csv', '引当')")
            conn.execute("INSERT INTO warning_event (warning_id, action, user_id, at) VALUES (1, 'resolve', 1, 'x')")
            conn.execute("INSERT INTO rms_memo (order_ref, memo, created_at) VALUES ('x', 'm', 'x')")
            conn.commit()
        save_run(self.db, "b.csv", NOW, 3, 1)
        connect(self.db).close()  # 2 回目は何もしない
        columns = [row[1] for row in self.query("PRAGMA table_info(warning)")]
        self.assertEqual(columns[-4:], [name for name, _ in ADDED_COLUMNS])
        self.assertEqual(self.query("SELECT category, shortage FROM warning"), [("引当", None)])
        for table in ("app_user", "warning_event", "rms_memo", "import_run"):
            self.assertEqual(self.query(f"SELECT COUNT(*) FROM {table}")[0][0], 1)

    def test_run_counts_are_kept_once_per_csv_for_half_a_year(self) -> None:
        save_run(self.db, "old.csv", NOW - KEEP_DONE - timedelta(days=1), 9, 9)
        save_run(self.db, "a.csv", NOW, 5, 0)
        save_run(self.db, "a.csv", NOW, 7, 7)
        self.assertEqual(self.query("SELECT * FROM import_run"), [("a.csv", "2026-12-11 09:32:00", 5, 0)])

    def test_open_rows_skip_done_old_and_reopened(self) -> None:
        since = NOW - timedelta(days=30)
        self.assertEqual(open_rows(self.db, since), [])
        self.assertFalse(self.db.exists())  # 読むだけでは作らない
        save(self.db, ROWS, "old.csv", since - timedelta(seconds=1))
        save(self.db, [{**ROWS[0], "明細番号": str(i)} for i in range(1, 4)], "a.csv", NOW)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE warning SET status = 'done' WHERE id = 3")
            conn.execute("INSERT INTO warning_event (warning_id, action, at) VALUES (4, 'reopen', 'x')")
            conn.commit()
        self.assertEqual(
            open_rows(self.db, since),
            [{"id": 5, "category": "引当", "order_no": "202369470", "order_ref": "503-1111111-2222222", "line_no": "3"}],
        )

    def test_auto_resolve_writes_reason_and_history_only_for_open_rows(self) -> None:
        save(self.db, [{**ROWS[0], "明細番号": str(i)} for i in range(1, 4)], "a.csv", NOW)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE warning SET status = 'done', resolved_at = 'x', memo = '人のメモ' WHERE id = 2")
            conn.execute("INSERT INTO warning_event (warning_id, action, at) VALUES (3, 'reopen', 'x')")
            conn.commit()
        self.assertEqual(auto_resolve(self.db, {1: "理由", 2: "理由", 3: "理由", 99: "理由"}, NOW), 1)
        self.assertEqual(
            self.query("SELECT status, resolved_by, resolved_at, memo FROM warning ORDER BY id"),
            [("done", None, "2026-12-11 09:32:00", "自動: 理由"), ("done", None, "x", "人のメモ"), ("open", None, None, None)],
        )
        self.assertEqual(
            self.query("SELECT warning_id, user_id, memo FROM warning_event WHERE action = 'auto'"), [(1, None, "自動: 理由")]
        )
        self.assertEqual(self.query("SELECT COUNT(*) FROM rms_memo")[0][0], 0)  # RMS には送らない
        self.assertEqual(auto_resolve(self.db, {}, NOW), 0)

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
