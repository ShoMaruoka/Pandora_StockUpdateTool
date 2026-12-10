"""メルカリ出荷通知の Chatwork の文面。Chatwork には接続しない。"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from mercari_ship_confirm import RunResult  # noqa: E402
from mercari_ship_notify import build_notices  # noqa: E402
from mercari_ship_rules import (  # noqa: E402
    ACTION_RECORD,
    ACTION_SEND,
    ACTION_SKIP,
    REASON_BAD_TRACKING,
    STATE_CANCELLED,
    STATE_MERCARI_SHIPPED,
    Decision,
    judge,
)
from ship_rules import JST  # noqa: E402

ORDER = "2Jaah869JsAPmvQinBCTZJ"
NOON = datetime(2026, 12, 10, 13, 0, tzinfo=JST)
EVENING = datetime(2026, 12, 10, 18, 0, tzinfo=JST)


def row(**overrides) -> dict:
    base = {"id": 1, "order_no": 501, "customer_no": "order_2Jaah869Js", "tw230_code": ORDER, "carrier_cd": 2,
            "carrier_name": "佐川急便", "tracking": "360412344454", "ship_date": date(2026, 12, 9),
            "updated": datetime(2026, 12, 8, 10, 0), "kubun": 120, "supplier_cd": None}
    base.update(overrides)
    return base


def sent(**overrides) -> Decision:
    return Decision(judge(row(**overrides)), ACTION_SEND, order_id=ORDER)


def csv_text(notice) -> str:
    return notice["csv"].decode("utf-8-sig") if notice.get("csv") else ""


class NoticeTest(unittest.TestCase):
    def test_sent(self):
        result = RunResult(sent=[sent()], recorded=[Decision(judge(row(id=2)), ACTION_RECORD, state=STATE_MERCARI_SHIPPED)])
        [notice] = build_notices(result, now=NOON, daily_total=0)
        self.assertTrue(notice["message"].startswith("[メルカリ出荷通知] 発送通知を送りました（注文 1 件、送り状 1 件）"))
        self.assertIn("メルカリ側で発送済み 1 件", notice["message"])
        self.assertIn(ORDER, csv_text(notice))
        self.assertIn("佐川急便", csv_text(notice))
        self.assertTrue(notice["filename"].startswith("mercari_ship_sent_"))

    def test_dry_run_uses_planned(self):
        [notice] = build_notices(RunResult(planned=[sent()]), now=NOON, daily_total=0, dry_run=True)
        self.assertIn("[dry-run] 発送通知を送る予定です", notice["message"])

    def test_failed(self):
        [notice] = build_notices(RunResult(status="failed", reason="認証", to_send=3, sent=[sent()]), now=NOON, daily_total=0)
        self.assertEqual(notice["message"], "[メルカリ出荷通知] 失敗しました。送れた 1 件、エラー 0 件、残り 2 件。理由: 認証")

    def test_errors_and_cancelled_are_sent_every_time(self):
        cancelled = Decision(judge(row(id=3)), ACTION_RECORD, order_id=ORDER, state=STATE_CANCELLED, notify=True)
        result = RunResult(errors=[(sent(id=2), "FAILED_PRECONDITION x")], notices=[cancelled])
        notices = build_notices(result, now=NOON, daily_total=0)
        self.assertEqual(len(notices), 2)
        self.assertIn("エラーにした送り状が 1 件", notices[0]["message"])
        self.assertIn("FAILED_PRECONDITION x", csv_text(notices[0]))
        self.assertIn("キャンセル", notices[1]["message"])

    def test_skipped_and_missing_only_in_the_evening(self):
        unknown = Decision(judge(row(id=4, tw230_code="")), ACTION_SKIP, reason="メルカリの注文が特定できない（発送待ちの一覧に無い）", notify=True)
        bad = judge(row(id=5, tracking="ABC"))
        missing = judge(row(id=6, ship_date=None))
        result = RunResult(notices=[unknown], unsendable=[bad, missing])
        self.assertEqual(build_notices(result, now=NOON, daily_total=0), [])
        notices = build_notices(result, now=EVENING, daily_total=4)
        self.assertEqual(len(notices), 2)  # ほかの通知があるので、合計だけの投稿はしない（Amazon と同じ）
        skipped = csv_text(notices[0])
        self.assertIn(REASON_BAD_TRACKING, skipped)
        self.assertIn("order_2Jaah869Js", skipped)  # 注文番号が分からないときは客先注文番号
        self.assertIn("1日以上", notices[1]["message"])

    def test_total_only_when_nothing_else_in_the_evening(self):
        [notice] = build_notices(RunResult(), now=EVENING, daily_total=4)
        self.assertEqual(notice["message"], "[メルカリ出荷通知] 本日の送信合計は 4 件です。")

    def test_daily_total_rides_on_the_sent_notice(self):
        [notice] = build_notices(RunResult(sent=[sent()]), now=EVENING, daily_total=5)
        self.assertIn("本日の送信合計は 5 件です。", notice["message"])

    def test_changed(self):
        record = {"メルカリ注文番号": ORDER, "送り状番号": "360412344454", "運送便CD": "2", "送った日時": "2026-12-09 13:00:00"}
        [notice] = build_notices(RunResult(changed=[(row(tracking="999988887777"), record)]), now=NOON, daily_total=0)
        self.assertIn("送った後に基幹で送り状が変わった", notice["message"])
        self.assertIn("999988887777", csv_text(notice))

    def test_nothing_to_say(self):
        self.assertEqual(build_notices(RunResult(), now=NOON, daily_total=0), [])


if __name__ == "__main__":
    unittest.main()
