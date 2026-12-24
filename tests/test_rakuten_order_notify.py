"""楽天・Yahoo 注文更新の通知。Chatwork には接続しない。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from rakuten_order_notify import DailyState, StoreResult, build_notices  # noqa: E402

MORNING = datetime(2026, 12, 15, 9, 30)
EVENING = datetime(2026, 12, 15, 18, 0)


def result(**kw):
    return StoreResult(name="pandora", label="パンドラ", **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = DailyState(Path(self.tmp.name) / "notify_state.json")

    def tearDown(self):
        self.tmp.cleanup()


class NoticeTest(Base):
    def test_nothing_sends_nothing(self):
        self.assertEqual(build_notices(result(), now=MORNING, state=self.state), [])

    def test_updated_counts_and_csv(self):
        rows = [
            {"処理": "info", "注文番号": "210619-1", "客先注文番号": "1", "内容": "メモ"},
            {"処理": "ship", "注文番号": "210619-2", "客先注文番号": "2", "内容": "送り状"},
            {"処理": "ship", "注文番号": "210619-3", "客先注文番号": "3", "内容": "送り状"},
        ]
        notices = build_notices(result(updated=rows), now=MORNING, state=self.state)
        self.assertEqual(len(notices), 1)
        msg = notices[0]["message"]
        self.assertTrue(msg.startswith("[楽天注文更新][パンドラ]"))
        self.assertIn("② 受注情報反映 1 件", msg)
        self.assertIn("① 運送便番号反映 2 件", msg)
        self.assertNotIn("④", msg)
        self.assertEqual(notices[0]["filename"], "rakuten_order_pandora_updated_20261215_093000.csv")
        self.assertIn("① 運送便番号反映".encode("utf-8"), notices[0]["csv"])

    def test_dry_run_wording(self):
        rows = [{"処理": "thanks", "注文番号": "x", "客先注文番号": "x", "内容": ""}]
        msg = build_notices(result(updated=rows), now=MORNING, state=self.state, dry_run=True)[0]["message"]
        self.assertIn("[dry-run]", msg)
        self.assertIn("予定", msg)

    def test_errors_and_changed_every_time(self):
        r = result(errors=[{"処理": "ship", "注文番号": "x", "客先注文番号": "x", "理由": "E"}],
                   changed=[{"注文番号": "y", "客先注文番号": "y", "理由": "送り状が変わった", "詳細": ""}])
        notices = build_notices(r, now=MORNING, state=self.state)
        self.assertEqual(len(notices), 2)
        self.assertIn("エラー", notices[0]["message"])
        self.assertIn("自動では送らなかった", notices[1]["message"])

    def test_stopped_every_time(self):
        notices = build_notices(result(stopped="認証エラー（401）"), now=MORNING, state=self.state)
        self.assertEqual(notices[0]["message"], "[楽天注文更新][パンドラ] 止まりました。理由: 認証エラー（401）")
        self.assertIsNone(notices[0]["csv"])


class DailyTest(Base):
    TODO = [{"注文番号": "x", "客先注文番号": "x", "理由": "送り状 2 件以上"}]

    def test_todo_only_evening_once(self):
        self.assertEqual(build_notices(result(todo=self.TODO), now=MORNING, state=self.state), [])
        first = build_notices(result(todo=self.TODO), now=EVENING, state=self.state)
        self.assertEqual(len(first), 1)
        self.assertIn("人が直す", first[0]["message"])
        self.assertEqual(build_notices(result(todo=self.TODO), now=EVENING.replace(minute=30), state=self.state), [])
        tomorrow = datetime(2026, 12, 16, 18, 0)
        self.assertEqual(len(build_notices(result(todo=self.TODO), now=tomorrow, state=self.state)), 1)

    def test_todo_state_per_store(self):
        build_notices(result(todo=self.TODO), now=EVENING, state=self.state)
        other = StoreResult(name="lifeplaza", label="ライフプラザ", todo=self.TODO)
        self.assertEqual(len(build_notices(other, now=EVENING, state=self.state)), 1)

    def test_dry_run_does_not_mark(self):
        build_notices(result(todo=self.TODO), now=EVENING, state=self.state, dry_run=True)
        self.assertFalse(self.state.done("pandora", "todo", EVENING.date()))

    def test_expiry_warning_once_a_day(self):
        near = datetime(2027, 2, 24, 23, 59, 59)
        now = datetime(2027, 2, 11, 9, 0)
        first = build_notices(result(expiry=near), now=now, state=self.state)
        self.assertEqual(len(first), 1)
        self.assertIn("残り 13 日", first[0]["message"])
        self.assertEqual(build_notices(result(expiry=near), now=now.replace(hour=9, minute=30), state=self.state), [])

    def test_auth_warning_once_a_day(self):
        build_notices(result(auth_warning="残り 7 日です"), now=MORNING, state=self.state, dry_run=True)
        first = build_notices(result(auth_warning="残り 7 日です"), now=MORNING, state=self.state)
        self.assertEqual([n["message"] for n in first], ["[楽天注文更新][パンドラ] 残り 7 日です"])
        self.assertEqual(build_notices(result(auth_warning="残り 7 日です"), now=EVENING, state=self.state), [])

    def test_expiry_far_no_warning(self):
        self.assertEqual(build_notices(result(expiry=datetime(2027, 2, 24, 23, 59, 59)), now=MORNING, state=self.state), [])

    def test_state_persists(self):
        path = Path(self.tmp.name) / "sub" / "state.json"
        s = DailyState(path)
        s.mark("pandora", "todo", date(2026, 12, 15))
        s.save()
        self.assertTrue(DailyState(path).done("pandora", "todo", date(2026, 12, 15)))
        self.assertFalse(DailyState(path).done("pandora", "todo", date(2026, 12, 16)))

    def test_broken_state_file_is_empty(self):
        path = Path(self.tmp.name) / "broken.json"
        path.write_text("{", encoding="utf-8")
        self.assertFalse(DailyState(path).done("pandora", "todo", date(2026, 12, 15)))


class DirectLabelTest(unittest.TestCase):
    def test_direct_and_notes_are_counted_by_name(self):
        rows = [{"処理": s, "注文番号": "x", "客先注文番号": "x", "内容": "c"} for s in ("notes", "direct", "direct")]
        with tempfile.TemporaryDirectory() as tmp:
            notices = build_notices(StoreResult(name="yahoo", label="Yahoo", updated=rows), now=MORNING,
                                    state=DailyState(Path(tmp) / "s.json"))
        self.assertIn("⑤ 直送の振り分け 2 件、Yahoo の社内メモ 1 件", str(notices[0]))


if __name__ == "__main__":
    unittest.main()
