"""注残警告のメモを RMS に送る（No.51）。SQLite は一時フォルダ、RMS は偽物。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

import rakuten_order_update as up  # noqa: E402
from order_warnings_store import connect  # noqa: E402
from rakuten_rms import RmsOrderError, RmsStop  # noqa: E402
from rms_memo_queue import MemoQueue, db_path, load_jobs  # noqa: E402
from test_rakuten_order_update import NOW, PANDORA, FakeKikan, FakeRms, rorder, standard  # noqa: E402

N1 = "210619-20261215-0000000001"
PLUS = "431717-20261215-0000000009"


class MemoBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "data" / "order_warnings" / "order_warnings.db"

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, order_ref, memo, status="pending", tries=0):
        with closing(connect(self.db)) as conn:
            with conn:
                conn.execute("INSERT INTO rms_memo (order_ref, memo, created_at, status, tries) VALUES (?, ?, '2026-12-15 09:00:00', ?, ?)",
                             (order_ref, memo, status, tries))

    def rows(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT order_ref, status, tries, sent_at, reason FROM rms_memo ORDER BY id").fetchall()

    def queue(self, dry_run=False):
        return MemoQueue(self.db, load_jobs(self.db), dry_run=dry_run)

    def send(self, rms, dry_run=False, order=None):
        result = up.StoreResult(PANDORA.name, PANDORA.label)
        up.send_memos(PANDORA, rms, self.queue(dry_run), result, now=NOW, order=order, dry_run=dry_run,
                      audit_path=self.dir / "audit_memo.csv")
        return result


class QueueTest(MemoBase):
    def test_no_database_is_empty_and_not_created(self):
        self.assertEqual(load_jobs(self.db), [])
        self.assertFalse(self.db.exists())

    def test_only_pending_and_error_oldest_first(self):
        for status in ("sent", "error", "canceled", "pending", "skipped"):
            self.add(N1, status, status)
        self.assertEqual([j.memo for j in load_jobs(self.db)], ["error", "pending"])

    def test_db_path_from_settings(self):
        self.assertEqual(db_path(self.dir), self.dir / "data" / "order_warnings" / "order_warnings.db")
        (self.dir / "settings.json").write_text('{"ORDER_WARNINGS_DB": "X:/w.db"}', encoding="utf-8")
        self.assertEqual(db_path(self.dir), Path("X:/w.db"))


class SendTest(MemoBase):
    def test_appends_and_marks_sent(self):
        self.add(N1, "欠品のため直送")
        self.add(PLUS, "ほかの店舗は送らない")
        rms = FakeRms({}, [rorder("0000000001", memo="■ 準備OK")])
        result = self.send(rms)
        self.assertEqual(rms.calls, [("memo", N1, "■ 準備OK　欠品のため直送")])
        self.assertEqual(self.rows()[0][:3], (N1, "sent", 1))
        self.assertEqual(self.rows()[1][1], "pending")
        self.assertEqual(result.updated[0]["処理"], "memo")
        self.assertTrue((self.dir / "audit_memo.csv").exists())

    def test_two_memos_same_order_both_appended(self):
        self.add(N1, "1 回目")
        self.add(N1, "2 回目")
        rms = FakeRms({}, [rorder("0000000001", memo="■")])
        self.send(rms)
        self.assertEqual([c[2] for c in rms.calls], ["■　1 回目", "■　1 回目　2 回目"])

    def test_already_written_is_not_sent_again(self):
        self.add(N1, "欠品")
        rms = FakeRms({}, [rorder("0000000001", memo="■　欠品")])
        self.send(rms)
        self.assertEqual(rms.calls, [])
        self.assertEqual(self.rows()[0][1], "sent")

    def test_missing_order_too_long_and_rejected_are_skipped(self):
        self.add(N1, "長い")
        self.add("210619-20261215-0000000002", "無い")
        self.add("210619-20261215-0000000003", "断られる")
        rms = FakeRms({}, [rorder("0000000001", memo="a" * 999), rorder("0000000003")],
                      fail={("memo", "210619-20261215-0000000003"): RmsOrderError("400: 不正な文字")})
        result = self.send(rms)
        self.assertEqual([r[1] for r in self.rows()], ["skipped"] * 3)
        self.assertEqual(len(result.errors), 3)
        self.assertIn("1,000 文字", self.rows()[0][4])

    def test_stop_marks_error_then_skips_after_three(self):
        self.add(N1, "x")
        rms = FakeRms({}, [rorder("0000000001")], fail={("memo", N1): RmsStop("通信エラー")})
        for expected in (("error", 1), ("error", 2)):
            with self.assertRaises(RmsStop):
                self.send(rms)
            self.assertEqual(self.rows()[0][1:3], expected)
        with self.assertRaises(RmsStop):
            result = self.send(rms)
        self.assertEqual(self.rows()[0][1:3], ("skipped", 3))

    def test_dry_run_writes_nothing(self):
        self.add(N1, "x")
        rms = FakeRms({}, [rorder("0000000001")])
        result = self.send(rms, dry_run=True)
        self.assertEqual(rms.calls, [])
        self.assertEqual(self.rows()[0][1], "pending")
        self.assertEqual(len(result.updated), 1)

    def test_canceled_while_sending_is_not_overwritten(self):
        self.add(N1, "x")
        queue = self.queue()
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE rms_memo SET status = 'canceled'")
            conn.commit()
        queue.mark(queue.jobs[0], "sent", NOW)
        self.assertEqual(self.rows()[0][1], "canceled")


class RunTest(MemoBase):
    def test_normal_run_sends_memo_before_info(self):
        self.add(N1, "欠品")
        rms, kikan = standard()
        up.run_rakuten(PANDORA, rms, kikan, up.Records(self.dir / "sent.csv", dry_run=False), now=NOW,
                       steps=[up.STEP_MEMO, *up.STEPS], order=None, dry_run=False, audit_path=self.dir / "audit_x.csv",
                       memos=self.queue())
        self.assertEqual(rms.calls[0], ("memo", N1, "■ 準備OK　欠品"))
        # ② はそのあと RMS から読み直したメモ（偽物では元のまま）に基幹のメモを足す
        self.assertEqual(self.rows()[0][1], "sent")

    def test_memo_only_without_jobs_touches_nothing(self):
        with mock.patch.object(up, "ROOT", self.dir), mock.patch("business_day.closed_reason") as closed, \
                mock.patch.object(up, "_notify") as notify:
            code = up._main(["--only", "memo"], self.dir / "out")
        self.assertEqual(code, 0)
        closed.assert_not_called()
        notify.assert_not_called()
        self.assertFalse((self.dir / "out" / "run.lock").exists())

    def test_memo_only_skips_when_locked(self):
        self.add(N1, "x")
        lock = up.Lock(self.dir / "out" / "run.lock")
        self.assertTrue(lock.acquire())
        with mock.patch.object(up, "ROOT", self.dir), mock.patch("rakuten_rms.load_secret") as secret:
            code = up._main(["--only", "memo"], self.dir / "out")
        lock.release()
        self.assertEqual(code, 0)
        secret.assert_not_called()
        self.assertEqual(self.rows()[0][1], "pending")

    def test_memo_only_sends(self):
        self.add(N1, "欠品")
        rms = FakeRms({}, [rorder("0000000001", memo="■")])
        with mock.patch.object(up, "ROOT", self.dir), \
                mock.patch("rakuten_rms.load_secret", return_value={"service_secret": "s", "license_key": "k"}), \
                mock.patch("rakuten_rms.Rms", return_value=rms), mock.patch.object(up, "_notify") as notify:
            code = up._main(["--only", "memo"], self.dir / "out")
        self.assertEqual(code, 0)
        self.assertEqual(rms.calls, [("memo", N1, "■　欠品")])
        self.assertEqual(notify.call_args[0][0][0].updated[0]["処理"], "memo")
        self.assertFalse((self.dir / "out" / "run.lock").exists())


if __name__ == "__main__":
    unittest.main()
