"""Amazon 出荷通知の Chatwork 通知の組み立て。Chatwork には接続しない。"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))

from amazon_ship_confirm import Planned, RunResult  # noqa: E402
from ship_notify import build_ship_notices, daily_sent_count  # noqa: E402
from ship_rules import (  # noqa: E402
    ACTION_RECORD,
    ACTION_SEND,
    ACTION_SKIP,
    JST,
    REASON_NO_SHIP_DATE,
    REASON_ORDER_NOT_FOUND,
    STATE_AMAZON_SHIPPED,
    STATE_CANCELLED,
    STATE_SECOND_BOX,
    Decision,
    judge,
)

AFTERNOON = datetime(2026, 11, 25, 13, 0, tzinfo=JST)
EVENING = datetime(2026, 11, 25, 18, 0, tzinfo=JST)


def row(t940_id, amazon_id="250-0000000-0000001", **overrides):
    base = {
        "id": t940_id,
        "order_no": 9000 + t940_id,
        "remark": f"a-{amazon_id}",
        "carrier_cd": 2,
        "carrier_name": "佐川急便",
        "tracking": f"3604-0000-{t940_id:04d}",
        "ship_date": datetime(2026, 11, 25),
        "updated": datetime(2026, 11, 25, 12, 0),
    }
    base.update(overrides)
    return base


def sent(t940_id, amazon_id="250-0000000-0000001"):
    decision = Decision(judge(row(t940_id, amazon_id)), ACTION_SEND, items=[{"orderItemId": "A", "quantity": 1}])
    return Planned(decision, None, ship_date="2026-11-25T03:00:00Z")


def decision(t940_id, action, state=None, reason=None, notify=False):
    return Decision(judge(row(t940_id)), action, state=state, reason=reason, notify=notify)


def csv_text(notice):
    return notice["csv"].decode("utf-8-sig")


class NoticeTest(unittest.TestCase):
    def test_quiet_afternoon_has_no_post(self):
        self.assertEqual(build_ship_notices(RunResult(), now=AFTERNOON, daily_total=0), [])

    def test_sent_summary_counts_orders_and_boxes(self):
        result = RunResult(sent=[sent(1), sent(2, "250-0000000-0000002")])
        result.recorded = [decision(3, ACTION_RECORD, STATE_AMAZON_SHIPPED), decision(4, ACTION_RECORD, STATE_SECOND_BOX)]
        notices = build_ship_notices(result, now=AFTERNOON, daily_total=2)
        self.assertEqual(len(notices), 1)
        message = notices[0]["message"]
        self.assertIn("注文 2 件", message)
        self.assertIn("送り状 2 件", message)
        self.assertIn("Amazon側で出荷済み 1 件", message)
        text = csv_text(notices[0])
        self.assertIn("Amazon注文番号,受注番号,送り状番号,配送業者,配送方法,出荷日時", text)
        self.assertIn("250-0000000-0000002,9002,360400000002,Sagawa,佐川急便,2026-11-25T03:00:00Z", text)
        self.assertTrue(notices[0]["filename"].startswith("ship_sent_"))

    def test_dry_run_shows_planned_sends(self):
        result = RunResult(planned=[sent(1), sent(2)])
        notices = build_ship_notices(result, now=AFTERNOON, daily_total=0, dry_run=True)
        self.assertEqual(len(notices), 1)
        self.assertIn("dry-run", notices[0]["message"])
        self.assertIn("送る予定", notices[0]["message"])
        self.assertIn("送り状 2 件", notices[0]["message"])
        self.assertIn(",9002,", csv_text(notices[0]))

    def test_errors_are_a_separate_post_with_csv(self):
        result = RunResult(sent=[sent(1)], errors=[(sent(2), 400, "InvalidInput: carrierCode")])
        notices = build_ship_notices(result, now=AFTERNOON, daily_total=1)
        self.assertEqual(len(notices), 2)
        self.assertIn("エラー", notices[1]["message"])
        text = csv_text(notices[1])
        self.assertIn("Amazon注文番号,受注番号,送り状番号,理由", text)
        self.assertIn("400 InvalidInput: carrierCode", text)

    def test_cancel_and_changed_are_posted_immediately(self):
        result = RunResult(notices=[decision(1, ACTION_RECORD, STATE_CANCELLED, notify=True)])
        result.changed = [(row(2, tracking="9999"), {"送り状番号": "360400000002", "運送便CD": "2", "送った日時": "2026-11-24 13:00:01"})]
        notices = build_ship_notices(result, now=AFTERNOON, daily_total=0)
        messages = [n["message"] for n in notices]
        self.assertTrue(any("キャンセル" in m for m in messages))
        self.assertTrue(any("送った後" in m for m in messages))
        changed = next(n for n in notices if "送った後" in n["message"])
        self.assertIn("9999", csv_text(changed))

    def test_repeating_problems_wait_for_evening(self):
        result = RunResult(
            unsendable=[judge(row(1, remark="a-250-123")), judge(row(2, carrier_cd=1))],
            notices=[decision(3, ACTION_SKIP, reason=REASON_ORDER_NOT_FOUND, notify=True)],
        )
        self.assertEqual(build_ship_notices(result, now=AFTERNOON, daily_total=0), [])
        notices = build_ship_notices(result, now=EVENING, daily_total=0)
        skipped = next(n for n in notices if "送らなかった" in n["message"])
        text = csv_text(skipped)
        self.assertIn("受注番号,Amazon注文番号,送り状番号,理由", text)
        self.assertEqual(text.count("\n"), 4)  # 見出しと3件

    def test_missing_ship_date_after_one_day_in_evening(self):
        fresh = judge(row(1, ship_date=None, updated=datetime(2026, 11, 25, 9, 0)))
        old = judge(row(2, ship_date=None, updated=datetime(2026, 11, 24, 17, 0)))
        result = RunResult(unsendable=[fresh, old])
        notices = build_ship_notices(result, now=EVENING, daily_total=0)
        missing = next(n for n in notices if "空" in n["message"])
        text = csv_text(missing)
        self.assertIn("受注番号,Amazon注文番号,運送便,入力日時", text)
        self.assertIn("9002", text)
        self.assertNotIn("9001", text)
        self.assertNotIn(REASON_NO_SHIP_DATE, [n["message"] for n in notices if "送らなかった" in n["message"]])

    def test_evening_total_when_nothing_else(self):
        notices = build_ship_notices(RunResult(), now=EVENING, daily_total=37)
        self.assertEqual(len(notices), 1)
        self.assertIn("37", notices[0]["message"])

    def test_evening_total_is_added_to_summary(self):
        notices = build_ship_notices(RunResult(sent=[sent(1)]), now=EVENING, daily_total=37)
        self.assertEqual(len(notices), 1)
        self.assertIn("37", notices[0]["message"])

    def test_failed_is_text_only(self):
        result = RunResult(status="failed", reason="出荷通知を止めました（403）: Unauthorized", sent=[sent(1)], to_send=5)
        notices = build_ship_notices(result, now=AFTERNOON, daily_total=1)
        failed = notices[0]
        self.assertIsNone(failed["csv"])
        self.assertIn("失敗", failed["message"])
        self.assertIn("送れた 1 件", failed["message"])
        self.assertIn("残り 4 件", failed["message"])
        self.assertIn("403", failed["message"])


class DailyCountTest(unittest.TestCase):
    def test_counts_today_sent_only(self):
        records = [
            {"状態": "送れた", "送った日時": "2026-11-25 13:00:01"},
            {"状態": "送れた", "送った日時": "2026-11-25 15:00:02"},
            {"状態": "送れた", "送った日時": "2026-11-24 18:00:00"},
            {"状態": "エラー", "送った日時": "2026-11-25 13:00:03"},
        ]
        self.assertEqual(daily_sent_count(records, date(2026, 11, 25)), 2)


if __name__ == "__main__":
    unittest.main()


class DeliverTest(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def notices(self):
        return [{"message": "a", "csv": None, "filename": None},
                {"message": "b", "csv": "x\n1\n".encode("utf-8-sig"), "filename": "ship_errors_1.csv"}]

    def test_dry_run_saves_and_does_not_post(self):
        from amazon_ship_confirm import deliver

        posted = []
        deliver(self.notices(), dry_run=True, output_dir=self.out, post=posted.append)
        self.assertEqual(posted, [])
        self.assertTrue((self.out / "preview" / "ship_errors_1.csv").exists())

    def test_post_failure_does_not_stop_others(self):
        from amazon_ship_confirm import deliver

        posted = []

        def post(notice):
            posted.append(notice["message"])
            if notice["message"] == "a":
                raise SystemExit("Chatwork へ接続できません")

        self.assertFalse(deliver(self.notices(), dry_run=False, output_dir=self.out, post=post))
        self.assertEqual(posted, ["a", "b"])
