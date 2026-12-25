"""楽天・Yahoo 注文更新の本体。RMS・Yahoo・基幹・Chatwork には接続しない。"""
from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import rakuten_order_update as up  # noqa: E402
from rakuten_rms import Order, Package, RmsOrderError, RmsStop, Shipping  # noqa: E402
from rakuten_rules import DIRECT_FIXED, DIRECT_OTHER, DIRECT_WAITING, DirectState, Slip  # noqa: E402
from rakuten_stores import get_store  # noqa: E402
from yahoo_orders import YahooOrder, YahooOrderError  # noqa: E402

NOW = datetime(2026, 12, 15, 10, 0)
TODAY = NOW.date()
PANDORA = get_store("pandora")
YAHOO = get_store("yahoo")


def rorder(no10, progress=300, sub=None, memo="", ship_date="", numbers=("",), order_date=TODAY):
    shippings = tuple(Shipping(1000 + i, n, "1000", ship_date) for i, n in enumerate(numbers))
    return Order(f"210619-20261215-{no10}", progress, sub, order_date, memo, "", (Package(555, shippings),))


class FakeRms:
    def __init__(self, searches, orders, fail=None):
        self.searches = searches  # {(progress, sub): [numbers]}
        self.orders = {o.number: o for o in orders}
        self.calls = []
        self.fail = fail or {}  # {(method, number): exception}

    def license_expiry(self):
        return datetime(2027, 2, 24, 23, 59, 59)

    def search_orders(self, progresses, subs, start, end):
        return list(self.searches.get((progresses[0], subs[0]), []))

    def get_orders(self, numbers):
        return [self.orders[n] for n in numbers if n in self.orders]

    def _call(self, name, number, *args):
        exc = self.fail.get((name, number))
        if exc:
            raise exc
        self.calls.append((name, number, *args))

    def update_memo(self, number, memo, delivery_date=""):
        self._call("memo", number, memo)

    def update_shipping(self, number, basket_id, shippings):
        self._call("shipping", number, basket_id, list(shippings))

    def update_substatus(self, number, sub):
        self._call("substatus", number, sub)


class FakeKikan:
    def __init__(self, info=None, slips=None, multi=None, dates=None, direct=None):
        self._info = info or {}
        self._slips = slips or {}
        self._multi = multi or {}
        self._dates = dates or {}
        self._direct = direct or {}

    def order_dates(self, cno):
        return self._dates.get(cno, [TODAY])

    def info(self, cno):
        return self._info.get(cno)

    def direct(self, cno):
        return self._direct.get(cno, DirectState(DIRECT_OTHER))

    def slips(self, cno, lookback=None):
        return self._slips.get(cno, [])

    def multi(self, cno):
        return self._multi.get(cno, False)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def records(self, dry_run=False):
        return up.Records(self.dir / "sent.csv", dry_run=dry_run)

    def run_rakuten(self, rms, kikan, dry_run=False, steps=up.STEPS, order=None, tt200=None):
        return up.run_rakuten(PANDORA, rms, kikan, self.records(dry_run), now=NOW, steps=steps, order=order,
                              dry_run=dry_run, audit_path=self.dir / "audit.csv", write_tt200=tt200)


def standard():
    info_target = rorder("0000000001", memo="■ 準備OK")
    info_100 = rorder("0000000002", progress=100, memo="納期未回答")
    not_marked = rorder("0000000003", memo="まだ")
    thanks = rorder("0000000004", sub=PANDORA.substatus_thanks, ship_date="2026-12-15")
    ship = rorder("0000000005", sub=PANDORA.substatus_ship_todo, ship_date="2026-12-15")
    rms = FakeRms({
        (100, -1): [info_100.number],
        (300, -1): [info_target.number, not_marked.number],
        (300, PANDORA.substatus_thanks): [thanks.number],
        (300, PANDORA.substatus_ship_todo): [ship.number],
    }, [info_target, info_100, not_marked, thanks, ship])
    kikan = FakeKikan(
        info={"0000000001": {"ship": "2026-12-16 00:00:00.000　", "memo": "発注Ⅱ"},
              "0000000002": {"ship": "", "memo": "注残"},
              "0000000003": {"ship": "", "memo": "x"}},
        slips={"0000000004": [Slip("111122223333", "1001", TODAY)],
               "0000000005": [Slip("444455556666", "1002", TODAY), Slip("777788889999", "1002", TODAY)]},
    )
    return rms, kikan


class RakutenRunTest(Base):
    def test_one_run_info_thanks_ship(self):
        rms, kikan = standard()
        tt200 = []
        result = self.run_rakuten(rms, kikan, tt200=tt200.append)
        self.assertEqual(result.stopped, "")
        calls = rms.calls
        n1, n2, n4, n5 = (f"210619-20261215-000000000{i}" for i in (1, 2, 4, 5))
        # ② 「■」の 300: メモ・発送日・サンクス【未】
        self.assertIn(("memo", n1, "発注2 ■ 準備OK"), calls)
        ship1 = [c for c in calls if c[0] == "shipping" and c[1] == n1][0]
        self.assertEqual(ship1[3], [Shipping(1000, "", "1000", "2026-12-16")])
        self.assertIn(("substatus", n1, PANDORA.substatus_thanks), calls)
        # ② 100: 「納期未回答」を消す。サンクス【未】にはしない
        self.assertIn(("memo", n2, "注残 "), calls)
        self.assertFalse([c for c in calls if c[0] == "substatus" and c[1] == n2])
        # 「■」の無い 300 は対象外
        self.assertFalse([c for c in calls if c[1].endswith("0000000003")])
        # ④ 今日出荷・1 件・ヤマト → 送り状を空の明細に入れて【済】
        ship4 = [c for c in calls if c[0] == "shipping" and c[1] == n4][0]
        self.assertEqual(ship4[3], [Shipping(1000, "111122223333", "1001", "2026-12-15")])
        self.assertIn(("substatus", n4, PANDORA.substatus_ship_done), calls)
        # ① 2 件 → 送るが【未】のまま（サブステータスは呼ばない）、人が直す一覧へ
        ship5 = [c for c in calls if c[0] == "shipping" and c[1] == n5][0]
        self.assertEqual([s.number for s in ship5[3]], ["444455556666", "777788889999"])
        self.assertEqual(ship5[3][0].detail_id, 1000)
        self.assertIsNone(ship5[3][1].detail_id)
        self.assertFalse([c for c in calls if c[0] == "substatus" and c[1] == n5])
        self.assertEqual(result.todo[0]["注文番号"], n5)
        self.assertIn("送り状 2 件以上", result.todo[0]["理由"])
        # TT200 は ② だけ
        self.assertEqual(sorted(tt200), sorted([n1, n2]))
        self.assertEqual({r["処理"] for r in result.updated}, {"info", "thanks", "ship"})
        self.assertTrue((self.dir / "audit.csv").exists())

    def test_second_run_sends_nothing_again(self):
        rms, kikan = standard()
        self.run_rakuten(rms, kikan)
        first = len(rms.calls)
        # 次の回も同じ検索結果が返る（RMS 側がまだ変わっていない想定）
        result = self.run_rakuten(rms, kikan)
        again = rms.calls[first:]
        # ② は記録があるので送らない。④ は送り状は送り済みで【済】だけ。① は全部送り済みで【未】のまま → 何もしない
        self.assertFalse([c for c in again if c[0] in ("memo", "shipping")])
        self.assertEqual([c[0] for c in again], ["substatus"])
        self.assertEqual(result.errors, [])

    def test_resume_after_error_does_not_repeat_memo(self):
        rms, kikan = standard()
        n1 = "210619-20261215-0000000001"
        rms.fail[("shipping", n1)] = RmsOrderError("400: E")
        result = self.run_rakuten(rms, kikan, steps=["info"])
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(len([c for c in rms.calls if c[0] == "memo" and c[1] == n1]), 1)
        rms.fail.clear()
        result = self.run_rakuten(rms, kikan, steps=["info"])
        self.assertEqual(len([c for c in rms.calls if c[0] == "memo" and c[1] == n1]), 1)
        self.assertTrue([c for c in rms.calls if c[0] == "shipping" and c[1] == n1])
        self.assertEqual(result.errors, [])

    def test_error_notified_once(self):
        rms, kikan = standard()
        n1 = "210619-20261215-0000000001"
        rms.fail[("memo", n1)] = RmsOrderError("400: E")
        self.assertEqual(len(self.run_rakuten(rms, kikan, steps=["info"]).errors), 1)
        self.assertEqual(len(self.run_rakuten(rms, kikan, steps=["info"]).errors), 0)

    def test_stop_halts_store(self):
        rms, kikan = standard()
        rms.fail[("memo", "210619-20261215-0000000001")] = RmsStop("認証エラー（401）")
        result = self.run_rakuten(rms, kikan)
        self.assertIn("401", result.stopped)
        # 止まる前の注文（100 の 0000000002。メモだけ）は済み、止まった後の ④ ① は送らない
        self.assertEqual(rms.calls, [("memo", "210619-20261215-0000000002", "注残 ")])
        self.assertEqual(len(result.updated), 1)

    def test_error_limit_stops(self):
        orders = [rorder(f"{i:010d}", sub=PANDORA.substatus_thanks) for i in range(1, 23)]
        rms = FakeRms({(300, PANDORA.substatus_thanks): [o.number for o in orders]}, orders)
        for o in orders:
            rms.fail[("substatus", o.number)] = RmsOrderError("E")
        kikan = FakeKikan(info={f"{i:010d}": {"ship": "2026-12-15 00:00:00.000", "memo": ""} for i in range(1, 23)})
        result = self.run_rakuten(rms, kikan, steps=["thanks"])
        self.assertIn("21 件", result.stopped)

    def test_dry_run_sends_and_records_nothing(self):
        rms, kikan = standard()
        tt200 = []
        result = self.run_rakuten(rms, kikan, dry_run=True, tt200=tt200.append)
        self.assertEqual(rms.calls, [])
        self.assertEqual(tt200, [])
        self.assertFalse((self.dir / "sent.csv").exists())
        self.assertTrue((self.dir / "audit.csv").exists())
        self.assertEqual(len(result.updated), 4)

    def test_order_filter(self):
        rms, kikan = standard()
        n4 = "210619-20261215-0000000004"
        self.run_rakuten(rms, kikan, order=n4)
        self.assertEqual({c[1] for c in rms.calls}, {n4})

    def test_old_order_notified_once_and_not_sent(self):
        rms, kikan = standard()
        kikan._dates["0000000004"] = [date(2025, 1, 5), TODAY]
        result = self.run_rakuten(rms, kikan, steps=["thanks"])
        self.assertEqual(rms.calls, [])
        self.assertEqual(result.changed[0]["理由"], "古い受注が混ざる")
        self.assertEqual(self.run_rakuten(rms, kikan, steps=["thanks"]).changed, [])

    def test_changed_tracking_notified_once(self):
        rms, kikan = standard()
        self.run_rakuten(rms, kikan, steps=["ship"])
        kikan._slips["0000000005"] = [Slip("999999999999", "1002", TODAY)]
        before = len(rms.calls)
        result = self.run_rakuten(rms, kikan, steps=["ship"])
        self.assertEqual(rms.calls[before:], [])
        self.assertEqual(result.changed[0]["理由"], "送った後に送り状が変わった")
        self.assertEqual(self.run_rakuten(rms, kikan, steps=["ship"]).changed, [])

    def test_thanks_not_shipping_today_stays(self):
        """出荷日が今日でない注文はサンクス【未】のまま（2026-12-15 丸岡さん。0226527501 の件）。空の発送日だけ入れる（No.70）。"""
        o = rorder("0000000004", sub=PANDORA.substatus_thanks)
        rms = FakeRms({(300, PANDORA.substatus_thanks): [o.number]}, [o])
        kikan = FakeKikan(info={"0000000004": {"ship": "2026-12-16 00:00:00.000　", "memo": ""}})
        result = self.run_rakuten(rms, kikan, steps=["thanks"])
        self.assertEqual(rms.calls, [("shipping", o.number, 555, [Shipping(1000, "", "1000", "2026-12-16")])])
        self.assertEqual(result.todo, [])

    def test_thanks_shipping_today_without_tracking_goes_todo(self):
        o = rorder("0000000004", sub=PANDORA.substatus_thanks)
        rms = FakeRms({(300, PANDORA.substatus_thanks): [o.number]}, [o])
        kikan = FakeKikan(info={"0000000004": {"ship": "2026-12-15 00:00:00.000　", "memo": ""}})
        self.run_rakuten(rms, kikan, steps=["thanks"])
        self.assertEqual(rms.calls, [("shipping", o.number, 555, [Shipping(1000, "", "1000", "2026-12-15")]),
                                     ("substatus", o.number, PANDORA.substatus_ship_todo)])

    def test_number_already_in_rms_not_sent(self):
        o = rorder("0000000005", sub=PANDORA.substatus_ship_todo, numbers=("111122223333",))
        rms = FakeRms({(300, PANDORA.substatus_ship_todo): [o.number]}, [o])
        kikan = FakeKikan(slips={"0000000005": [Slip("111122223333", "1001", TODAY)]})
        self.run_rakuten(rms, kikan, steps=["ship"])
        self.assertEqual(rms.calls, [("substatus", o.number, PANDORA.substatus_ship_done)])

    def test_info_once_per_progress(self):
        """100 で ② を送った注文も、300 で「■」が付いたら ② をもう一度送る（今の運用と同じ）。"""
        at100 = rorder("0000000001", progress=100, memo="")
        rms = FakeRms({(100, -1): [at100.number]}, [at100])
        kikan = FakeKikan(info={"0000000001": {"ship": "", "memo": "注残"}})
        self.run_rakuten(rms, kikan, steps=["info"])
        self.run_rakuten(rms, kikan, steps=["info"])
        self.assertEqual([c[0] for c in rms.calls], ["memo"])
        at300 = rorder("0000000001", progress=300, memo="注残  ■")
        rms2 = FakeRms({(300, -1): [at300.number]}, [at300])
        kikan._info["0000000001"]["memo"] = "発注処理"
        self.run_rakuten(rms2, kikan, steps=["info"])
        self.assertEqual(rms2.calls[0], ("memo", at300.number, "発注処理 注残  ■"))
        self.assertEqual(rms2.calls[1], ("substatus", at300.number, PANDORA.substatus_thanks))

    def test_memo_mark_keeps_todo_in_ship(self):
        o = rorder("0000000005", sub=PANDORA.substatus_ship_todo, memo="発注処理 Msg")
        rms = FakeRms({(300, PANDORA.substatus_ship_todo): [o.number]}, [o])
        kikan = FakeKikan(slips={"0000000005": [Slip("111122223333", "1001", TODAY)]})
        result = self.run_rakuten(rms, kikan, steps=["ship"])
        self.assertEqual([c[0] for c in rms.calls], ["shipping"])
        self.assertIn("Msg", result.todo[0]["理由"])
        # 次の回も【済】にしない（送り状は送り済み）
        self.run_rakuten(rms, kikan, steps=["ship"])
        self.assertEqual([c[0] for c in rms.calls], ["shipping"])

    def test_memo_mark_keeps_todo_in_thanks(self):
        o = rorder("0000000004", sub=PANDORA.substatus_thanks, memo="※要確認")
        rms = FakeRms({(300, PANDORA.substatus_thanks): [o.number]}, [o])
        kikan = FakeKikan(slips={"0000000004": [Slip("111122223333", "1001", TODAY)]})
        result = self.run_rakuten(rms, kikan, steps=["thanks"])
        self.assertEqual(rms.calls[0][0], "shipping")
        self.assertEqual(rms.calls[-1], ("substatus", o.number, PANDORA.substatus_ship_todo))
        self.assertIn("※", result.todo[0]["理由"])

    def test_memo_already_has_kikan_memo(self):
        o = rorder("0000000001", memo="発注 ■")
        rms = FakeRms({(300, -1): [o.number]}, [o])
        kikan = FakeKikan(info={"0000000001": {"ship": "", "memo": "発注"}})
        self.run_rakuten(rms, kikan, steps=["info"])
        self.assertEqual([c[0] for c in rms.calls], ["substatus"])


    def test_info_memo_over_limit_not_sent_and_noticed_once(self):
        """基幹のメモと合わせて 1,000 文字を超える注文は ② を送らず、一度だけ知らせる（No.51 Task 6）。"""
        o = rorder("0000000001", memo="■" + "a" * 990)
        rms = FakeRms({(300, -1): [o.number]}, [o])
        kikan = FakeKikan(info={"0000000001": {"ship": "", "memo": "基幹のメモ 12345"}})
        result = self.run_rakuten(rms, kikan, steps=["info"])
        self.assertEqual(rms.calls, [])
        self.assertEqual(result.changed[0]["理由"], "ひとことメモが 1,000 文字を超える")
        self.assertEqual(self.run_rakuten(rms, kikan, steps=["info"]).changed, [])

WAITING = DirectState(DIRECT_WAITING)
TOMORROW = TODAY + timedelta(days=1)
YESTERDAY = TODAY - timedelta(days=1)


def fixed(day):
    return DirectState(DIRECT_FIXED, day)


class DirectRunTest(Base):
    """⑤ メーカー直送の振り分け（No.67）。"""
    NO = "210619-20261215-0000000009"

    def one(self, sub, state, *, slips=(), run=1, **order):
        o = rorder("0000000009", sub=sub, **order)
        self.rms = FakeRms({(300, sub): [o.number]}, [o])
        kikan = FakeKikan(direct={"0000000009": state}, slips={"0000000009": list(slips)},
                          info={"0000000009": {"ship": "", "memo": "x"}},
                          dates={"0000000009": [order.get("order_date", TODAY)]})
        for _ in range(run):
            self.result = self.run_rakuten(self.rms, kikan)
        self.assertEqual(self.result.stopped, "")
        return self.rms.calls

    def test_waiting_goes_to_maker(self):
        calls = self.one(PANDORA.substatus_thanks, WAITING, slips=[Slip("1", "1001", TODAY)])
        self.assertEqual(calls, [("substatus", self.NO, PANDORA.substatus_maker)])

    def test_waiting_in_maker_or_wait_stays(self):
        for sub in (PANDORA.substatus_maker, PANDORA.substatus_wait):
            self.assertEqual(self.one(sub, WAITING), [])

    def test_fixed_future_in_thanks_sets_date_only(self):
        calls = self.one(PANDORA.substatus_thanks, fixed(TOMORROW))
        self.assertEqual(calls, [("shipping", self.NO, 555, [Shipping(1000, "", "1000", "2026-12-16")])])
        self.assertEqual(self.one(PANDORA.substatus_thanks, fixed(TOMORROW), ship_date="2026-12-16"), [])

    def test_fixed_in_maker_returns_to_thanks(self):
        calls = self.one(PANDORA.substatus_maker, fixed(TOMORROW), memo="納期未回答　仕入先A 1234567 ■")
        self.assertEqual(calls, [
            ("memo", self.NO, "仕入先A 1234567 ■"),
            ("shipping", self.NO, 555, [Shipping(1000, "", "1000", "2026-12-16")]),
            ("substatus", self.NO, PANDORA.substatus_thanks)])

    def test_moved_back_by_hand_is_left_alone(self):
        self.assertEqual(len(self.one(PANDORA.substatus_thanks, WAITING, run=3)), 1)

    def test_fixed_future_in_wait_stays(self):
        self.assertEqual(self.one(PANDORA.substatus_wait, fixed(TOMORROW)), [])

    def test_ship_day_sends_and_done_with_order_ship_date(self):
        for sub in (PANDORA.substatus_thanks, PANDORA.substatus_wait):
            (self.dir / "sent.csv").unlink(missing_ok=True)
            calls = self.one(sub, fixed(YESTERDAY), slips=[Slip("1111", "1001", None)])
            self.assertEqual(calls, [
                ("shipping", self.NO, 555, [Shipping(1000, "1111", "1001", "2026-12-14")]),
                ("substatus", self.NO, PANDORA.substatus_ship_done)])

    def test_ship_day_without_number_goes_todo(self):
        calls = self.one(PANDORA.substatus_wait, fixed(TODAY))
        self.assertEqual(calls, [("substatus", self.NO, PANDORA.substatus_ship_todo)])
        self.assertEqual(self.result.todo, [])

    def test_ship_day_exceptions_go_todo(self):
        two = [Slip("1", "1001", None), Slip("2", "1001", None)]
        for slips, memo in ((two, ""), ([Slip("1", "1000", None)], ""), ([Slip("1", "1001", None)], "※確認")):
            (self.dir / "sent.csv").unlink(missing_ok=True)
            calls = self.one(PANDORA.substatus_thanks, fixed(TODAY), slips=slips, memo=memo)
            self.assertEqual([c[0] for c in calls], ["shipping", "substatus"])
            self.assertEqual(calls[-1][2], PANDORA.substatus_ship_todo)
            self.assertEqual(len(self.result.todo), 1)

    def test_foreign_number_is_not_overlaid(self):
        # RMS に人が入れた番号（ダミーなど）がある: 番号は送らず【未】へ
        calls = self.one(PANDORA.substatus_wait, fixed(TODAY), slips=[Slip("1111", "1001", None)], numbers=("DUMMY",))
        self.assertEqual(calls, [("substatus", self.NO, PANDORA.substatus_ship_todo)])
        self.assertIn("販売管理に無い", self.result.todo[0]["理由"])
        # 【未】になった後の ① でも足さない。販売管理に番号が無くても知らせる
        for slips in ([Slip("1111", "1001", None)], []):
            self.assertEqual(self.one(PANDORA.substatus_ship_todo, fixed(TODAY), slips=slips, numbers=("DUMMY",)), [])
            self.assertEqual(len(self.result.todo), 1)

    def test_same_number_in_rms_is_done(self):
        calls = self.one(PANDORA.substatus_wait, fixed(TODAY), slips=[Slip("1111", "1001", None)], numbers=("1111",))
        self.assertEqual(calls, [("substatus", self.NO, PANDORA.substatus_ship_done)])

    def test_late_number_is_sent_by_ship_step_with_order_date(self):
        calls = self.one(PANDORA.substatus_ship_todo, fixed(YESTERDAY), slips=[Slip("1111", "1001", None)])
        self.assertEqual(calls[0][3], [Shipping(1000, "1111", "1001", "2026-12-14")])
        self.assertEqual(calls[1], ("substatus", self.NO, PANDORA.substatus_ship_done))

    def test_not_direct_in_maker_or_wait_is_left_alone(self):
        for sub in (PANDORA.substatus_maker, PANDORA.substatus_wait):
            self.assertEqual(self.one(sub, DirectState(DIRECT_OTHER), slips=[Slip("1", "1001", TODAY)]), [])

    def test_older_than_30_days_only_direct(self):
        old = TODAY - timedelta(days=45)
        slips = [Slip("1111", "1001", TODAY)]
        for sub in (PANDORA.substatus_thanks, PANDORA.substatus_ship_todo):
            self.assertEqual(self.one(sub, DirectState(DIRECT_OTHER), slips=slips, order_date=old), [])
            self.assertNotEqual(self.one(sub, fixed(TODAY), slips=slips, order_date=old), [])
            (self.dir / "sent.csv").unlink(missing_ok=True)

    def test_resume_after_error(self):
        o = rorder("0000000009", sub=PANDORA.substatus_maker)
        rms = FakeRms({(300, PANDORA.substatus_maker): [o.number]}, [o], fail={("substatus", o.number): RmsOrderError("x")})
        kikan = FakeKikan(direct={"0000000009": fixed(TOMORROW)})
        self.run_rakuten(rms, kikan)
        rms.fail = {}
        self.run_rakuten(rms, kikan)
        self.assertEqual(rms.calls[-1], ("substatus", o.number, PANDORA.substatus_thanks))

    def test_dry_run_changes_nothing(self):
        o = rorder("0000000009", sub=PANDORA.substatus_thanks)
        rms = FakeRms({(300, PANDORA.substatus_thanks): [o.number]}, [o])
        result = self.run_rakuten(rms, FakeKikan(direct={"0000000009": WAITING}), dry_run=True)
        self.assertEqual(rms.calls, [])
        self.assertFalse((self.dir / "sent.csv").exists())
        self.assertIn("メーカー納期未へ", result.updated[0]["内容"])

    def test_only_thanks_leaves_direct(self):
        o = rorder("0000000009", sub=PANDORA.substatus_thanks)
        rms = FakeRms({(300, PANDORA.substatus_thanks): [o.number]}, [o])
        kikan = FakeKikan(direct={"0000000009": fixed(TODAY)}, slips={"0000000009": [Slip("1", "1001", TODAY)]})
        self.run_rakuten(rms, kikan, steps=("thanks",))
        self.assertEqual(rms.calls, [])


class LateShipDateTest(Base):
    """発送日を後からでも入れる（No.70）。発送明細の無い注文と、後から出荷日が決まった在庫品。"""
    NO = "210619-20261215-0000000009"
    NEW = Shipping(None, "", "", "2026-12-16")  # 発送明細 ID なし = 足す

    def one(self, sub, ship, *, steps=up.STEPS, state=None, slips=(), run=1, dates=(TODAY,), dry_run=False, **order):
        order.setdefault("numbers", ())  # 発送明細なし
        o = rorder("0000000009", sub=sub, **order)
        self.rms = FakeRms({(300, -1 if sub is None else sub): [o.number], (100, -1): []}, [o])
        kikan = FakeKikan(info={"0000000009": {"ship": ship, "memo": "横浜 1234567"}}, slips={"0000000009": list(slips)},
                          direct={"0000000009": state} if state else {}, dates={"0000000009": list(dates)})
        for _ in range(run):
            self.result = self.run_rakuten(self.rms, kikan, steps=steps, dry_run=dry_run)
        self.assertEqual(self.result.stopped, "")
        return self.rms.calls

    def test_info_adds_a_detail(self):
        calls = self.one(None, "2026-12-16 00:00:00.000　", memo="■")
        self.assertEqual(calls[1], ("shipping", self.NO, 555, [self.NEW]))
        self.assertEqual([c[0] for c in calls], ["memo", "shipping", "substatus"])

    def test_no_basket_skips_the_date_only(self):
        o = Order(self.NO, 300, None, TODAY, "■", "", ())
        rms = FakeRms({(300, -1): [o.number]}, [o])
        self.run_rakuten(rms, FakeKikan(info={"0000000009": {"ship": "2026-12-16", "memo": "横浜"}}))
        self.assertEqual([c[0] for c in rms.calls], ["memo", "substatus"])

    def test_direct_adds_a_detail_once(self):
        calls = self.one(PANDORA.substatus_thanks, "", state=fixed(TOMORROW), run=3)
        self.assertEqual(calls, [("shipping", self.NO, 555, [self.NEW])])  # 反映が遅れても重ねて足さない
        (self.dir / "sent.csv").unlink()
        calls = self.one(PANDORA.substatus_maker, "", state=fixed(TOMORROW))
        self.assertEqual(calls, [("shipping", self.NO, 555, [self.NEW]), ("substatus", self.NO, PANDORA.substatus_thanks)])

    def test_stock_future_date_is_filled_once(self):
        for sub in (PANDORA.substatus_thanks, PANDORA.substatus_wait):
            (self.dir / "sent.csv").unlink(missing_ok=True)
            self.assertEqual(self.one(sub, "2026-12-16 00:00:00.000　", run=3), [("shipping", self.NO, 555, [self.NEW])])
            self.assertEqual(self.result.updated, [])
        (self.dir / "sent.csv").unlink()
        calls = self.one(PANDORA.substatus_thanks, "2026-12-16", numbers=("",))
        self.assertEqual(calls, [("shipping", self.NO, 555, [Shipping(1000, "", "1000", "2026-12-16")])])

    def test_stock_not_filled(self):
        for sub in (PANDORA.substatus_thanks, PANDORA.substatus_wait):
            for ship in ("", "2026-12-14 00:00:00.000　"):
                self.assertEqual(self.one(sub, ship), [], (sub, ship))
            self.assertEqual(self.one(sub, "2026-12-17", numbers=("",), ship_date="2026-12-16"), [])  # 上書きしない
            self.assertEqual(self.one(sub, "2026-12-16", dates=(date(2025, 1, 1),)), [])  # 古い受注が混ざる
            self.assertEqual(self.one(sub, "2026-12-16", dates=()), [])  # 基幹に受注が無い

    def test_stock_in_wait_never_moves(self):
        slips = [Slip("111122223333", "1001", TODAY)]
        self.assertEqual(self.one(PANDORA.substatus_wait, "2026-12-15", slips=slips), [])
        self.assertEqual(self.result.todo, [])

    def test_stock_in_maker_is_left_alone(self):
        self.assertEqual(self.one(PANDORA.substatus_maker, "2026-12-16"), [])

    def test_ship_day_without_slips_fills_then_moves(self):
        calls = self.one(PANDORA.substatus_thanks, "2026-12-15 00:00:00.000　")
        self.assertEqual(calls, [("shipping", self.NO, 555, [Shipping(None, "", "", "2026-12-15")]),
                                 ("substatus", self.NO, PANDORA.substatus_ship_todo)])

    def test_ship_day_with_slips_sends_one_detail(self):
        calls = self.one(PANDORA.substatus_thanks, "2026-12-15", slips=[Slip("111122223333", "1001", TODAY)])
        self.assertEqual(calls, [("shipping", self.NO, 555, [Shipping(None, "111122223333", "1001", "2026-12-15")]),
                                 ("substatus", self.NO, PANDORA.substatus_ship_done)])

    def test_sent_slip_is_not_followed_by_another_detail(self):
        # 送り状は送れたがサブステータスで失敗し、RMS の反映も遅れているとき
        self.records().add(up.K_SLIP, self.NO, "0000000009", tracking="111122223333", now=NOW)
        calls = self.one(PANDORA.substatus_thanks, "2026-12-15", slips=[Slip("111122223333", "1001", TODAY)])
        self.assertEqual(calls, [("substatus", self.NO, PANDORA.substatus_ship_done)])

    def test_slip_goes_into_the_added_detail(self):
        calls = self.one(PANDORA.substatus_ship_todo, "2026-12-15", numbers=("",), ship_date="2026-12-15",
                         slips=[Slip("111122223333", "1001", TODAY)])
        self.assertEqual(calls[0], ("shipping", self.NO, 555, [Shipping(1000, "111122223333", "1001", "2026-12-15")]))

    def test_only_and_dry_run(self):
        self.assertEqual(self.one(PANDORA.substatus_wait, "2026-12-16", steps=("direct",)), [])
        self.assertEqual(self.one(PANDORA.substatus_wait, "2026-12-16", dry_run=True), [])
        self.assertFalse((self.dir / "sent.csv").exists())
        self.assertIn("2026-12-16", self.result.updated[0]["内容"])

    def test_direct_in_wait_is_not_listed_twice(self):
        self.one(PANDORA.substatus_wait, "", state=fixed(TOMORROW))
        with (self.dir / "audit.csv").open(encoding="utf-8-sig", newline="") as f:
            self.assertEqual([r["処理"] for r in csv.DictReader(f)], ["direct"])


class FakeYahoo:
    def __init__(self, orders, notes=None):
        self.orders = orders
        self.calls = []
        self.notes = notes or {}  # {注文番号: 社内メモ / None（項目なし）/ 例外}
        self.listed = []

    def list_orders(self, status, start, end):
        self.listed.append(status)
        return [o for o in self.orders if o.store_status == status]

    def get_notes(self, order_id):
        value = self.notes.get(order_id, "")
        if isinstance(value, Exception):
            raise value
        return value

    def change_order(self, order_id, **kw):
        self.calls.append(("change", order_id, kw))

    def ship_status_processing(self, order_id):
        self.calls.append(("status", order_id))


def yorder(n, invoices=(), status=1, ship_status=1, time=datetime(2026, 12, 14, 20, 0)):
    return YahooOrder(f"pandora-{n}", time, status, None, "1000", invoices, ship_status)


class YahooRunTest(Base):
    def run_yahoo(self, api, kikan, steps=("info", "ship"), dry_run=False):
        return up.run_yahoo(YAHOO, api, kikan, self.records(dry_run), now=NOW, steps=list(steps), order=None,
                            dry_run=dry_run, audit_path=self.dir / "audit.csv")

    def test_info_today_and_ship_two_invoices(self):
        api = FakeYahoo([yorder("10031001")])
        kikan = FakeKikan(
            info={"dora-10031001": {"ship": "2026-12-15 00:00:00.000　", "memo": "x"}},
            slips={"dora-10031001": [Slip("a1", "1001", TODAY), Slip("a2", "1001", TODAY), Slip("a3", "1001", TODAY)]},
        )
        result = self.run_yahoo(api, kikan)
        self.assertEqual(api.calls[0], ("change", "pandora-10031001", {"ship_date": TODAY, "store_status": 5}))
        self.assertEqual(api.calls[1], ("status", "pandora-10031001"))
        self.assertEqual(api.calls[2], ("change", "pandora-10031001", {
            "ship_date": TODAY, "store_status": 5, "ship_company": "1001", "invoices": ("a1", "a2")}))
        self.assertIn("a3", result.todo[0]["理由"])
        # 次の回は何も送らない
        api.calls.clear()
        self.run_yahoo(api, kikan)
        self.assertEqual(api.calls, [])

    def test_future_date_then_today(self):
        api = FakeYahoo([yorder("10031001")])
        kikan = FakeKikan(info={"dora-10031001": {"ship": "2026-12-18 00:00:00.000", "memo": ""}})
        self.run_yahoo(api, kikan, steps=["info"])
        self.assertEqual(api.calls, [("change", "pandora-10031001", {"ship_date": date(2026, 12, 18), "store_status": None})])
        api.calls.clear()
        self.run_yahoo(api, kikan, steps=["info"])
        self.assertEqual(api.calls, [])
        kikan._info["dora-10031001"]["ship"] = "2026-12-15 00:00:00.000"
        self.run_yahoo(api, kikan, steps=["info"])
        self.assertEqual(api.calls[-1], ("status", "pandora-10031001"))

    def test_carrier_mapped_to_other(self):
        api = FakeYahoo([yorder("10031001")])
        kikan = FakeKikan(slips={"dora-10031001": [Slip("p1", "1003", date(2026, 12, 14))]})
        self.run_yahoo(api, kikan, steps=["ship"])
        self.assertEqual(api.calls[0][2]["ship_company"], "1000")
        self.assertIsNone(api.calls[0][2]["store_status"])

    def test_order_error_recorded(self):
        class Failing(FakeYahoo):
            def change_order(self, order_id, **kw):
                raise YahooOrderError("bad")
        kikan = FakeKikan(slips={"dora-10031001": [Slip("p1", "1001", TODAY)]})
        result = self.run_yahoo(Failing([yorder("10031001")]), kikan, steps=["ship"])
        self.assertEqual(len(result.errors), 1)


class YahooDirectTest(YahooRunTest):
    """Yahoo のメーカー直送・発送待ちの送り状番号・社内メモ（No.67）。"""
    NO, CNO = "pandora-10031009", "dora-10031009"

    def one(self, state, *, steps=("info", "direct", "ship"), slips=(), run=1, notes="", memo="", fresh=True, **order):
        if fresh:
            (self.dir / "sent.csv").unlink(missing_ok=True)
        api = FakeYahoo([yorder("10031009", **order)], notes={self.NO: notes})
        kikan = FakeKikan(direct={self.CNO: state}, slips={self.CNO: list(slips)},
                          info={self.CNO: {"ship": "", "memo": memo}},
                          dates={self.CNO: [order.get("time", datetime(2026, 12, 14)).date()]})
        for _ in range(run):
            self.result = self.run_yahoo(api, kikan, steps=steps)
        self.assertEqual(self.result.stopped, "")
        return api.calls

    def test_waiting(self):
        self.assertEqual(self.one(WAITING, slips=[Slip("1", "1001", TODAY)]),
                         [("change", self.NO, {"ship_date": None, "store_status": 4, "ship_company": "", "invoices": ()})])
        self.assertEqual(self.one(WAITING, status=4), [])
        self.assertEqual(self.one(WAITING, status=5), [])

    def test_fixed_future_moves_to_wait_with_date(self):
        for status in (1, 4):
            self.assertEqual(self.one(fixed(TOMORROW), status=status),
                             [("change", self.NO, {"ship_date": TOMORROW, "store_status": 5, "ship_company": "", "invoices": ()})])
        self.assertEqual(self.one(fixed(TOMORROW), status=5), [])

    def test_ship_day_from_start(self):
        calls = self.one(fixed(TODAY), slips=[Slip("a1", "1001", None)])
        self.assertEqual(calls, [
            ("change", self.NO, {"ship_date": TODAY, "store_status": 5, "ship_company": "1001", "invoices": ("a1",)}),
            ("status", self.NO)])

    def test_ship_day_in_wait(self):
        calls = self.one(fixed(YESTERDAY), status=5, slips=[Slip("a1", "1001", None)])
        self.assertEqual(calls, [
            ("change", self.NO, {"ship_date": YESTERDAY, "store_status": None, "ship_company": "1001", "invoices": ("a1",)}),
            ("status", self.NO)])
        self.assertEqual(self.one(fixed(TODAY), status=5), [("status", self.NO)])

    def test_shipped_order_is_not_set_back(self):
        for ship_status in (2, 3, 4, 0, None):
            for status in (1, 5):
                calls = self.one(fixed(TODAY), status=status, ship_status=ship_status)
                self.assertNotIn(("status", self.NO), calls)

    def test_existing_number_is_kept(self):
        calls = self.one(fixed(TODAY), status=5, ship_status=2, invoices=("DUMMY",), slips=[Slip("a1", "1001", None)])
        self.assertEqual(calls, [])
        self.assertIn("販売管理に無い", self.result.todo[0]["理由"])
        self.assertEqual(self.one(fixed(TODAY), status=5, ship_status=2, invoices=("a1",), slips=[Slip("a1", "1001", None)]), [])
        self.assertEqual(self.result.todo, [])

    def test_moved_back_by_hand_is_left_alone(self):
        self.assertEqual(len(self.one(WAITING, run=3)), 1)
        self.assertEqual(len(self.one(fixed(TOMORROW), run=3)), 1)

    def test_older_than_30_days(self):
        old = datetime(2026, 11, 1, 9, 0)
        self.assertEqual(len(self.one(WAITING, time=old)), 1)
        self.assertEqual(self.one(DirectState(DIRECT_OTHER), time=old, slips=[Slip("a1", "1001", TODAY)]), [])

    def test_stock_number_entered_after_move(self):
        # 在庫品: 朝に発送待ちへ移り、夕方に番号が入った
        other, slips = DirectState(DIRECT_OTHER), [Slip("a1", "1001", TODAY)]
        expected = [("change", self.NO, {"ship_date": TODAY, "store_status": None, "ship_company": "1001", "invoices": ("a1",)})]
        self.assertEqual(self.one(other, status=5, ship_status=2, slips=slips), expected)
        self.assertEqual(self.one(other, status=5, ship_status=2, slips=slips, run=2), expected)
        self.assertEqual(self.one(other, status=5, ship_status=2, slips=slips, invoices=("x",)), [])
        self.assertEqual(self.one(other, status=4, slips=slips), [])

    def test_notes_added_in_front_once(self):
        calls = self.one(DirectState(DIRECT_OTHER), steps=("notes",), notes="元のメモ\n2 行目", memo="横浜 1234567　", run=2)
        self.assertEqual(calls, [("change", self.NO, {"notes": "横浜 1234567 元のメモ\n2 行目"})])
        self.assertEqual(self.one(WAITING, steps=("notes",), notes="", memo="納期未回答　A 1234567"),
                         [("change", self.NO, {"notes": "納期未回答　A 1234567"})])

    def test_notes_not_written(self):
        cases = {"読めない": dict(notes=None, memo="m"), "読み取りエラー": dict(notes=YahooOrderError("x"), memo="m"),
                 "基幹のメモなし": dict(notes="a", memo=" "), "先頭に同じメモ": dict(notes="m a", memo="m"),
                 "発送待ち": dict(notes="a", memo="m", status=5)}
        for name, kw in cases.items():
            self.assertEqual(self.one(DirectState(DIRECT_OTHER), steps=("notes",), **kw), [], name)

    def test_notes_over_limit_noticed_once(self):
        self.assertEqual(self.one(DirectState(DIRECT_OTHER), steps=("notes",), notes="あ" * 500, memo="m"), [])
        self.assertEqual(len(self.result.changed), 1)
        self.one(DirectState(DIRECT_OTHER), steps=("notes",), notes="あ" * 500, memo="m", fresh=False)
        self.assertEqual(self.result.changed, [])

    def test_notes_failure_does_not_stop_move(self):
        orders = [yorder(str(20000000 + i)) for i in range(30)]

        class NoteFails(FakeYahoo):
            def change_order(self, order_id, **kw):
                if "notes" in kw:
                    raise YahooOrderError("notes")
                super().change_order(order_id, **kw)
        api = NoteFails(orders)
        cnos = [f"dora-{20000000 + i}" for i in range(30)]
        kikan = FakeKikan(direct={c: WAITING for c in cnos}, info={c: {"ship": "", "memo": "m"} for c in cnos})
        result = self.run_yahoo(api, kikan, steps=("direct", "notes"))
        self.assertEqual(result.stopped, "")
        self.assertEqual(len(api.calls), 30)

    def test_waiting_word_removed_when_fixed(self):
        steps = ("direct", "notes")
        calls = self.one(fixed(TOMORROW), status=4, steps=steps, notes="納期未回答　A 1234567 元")
        self.assertEqual(calls[0], ("change", self.NO, {"notes": "A 1234567 元"}))
        self.assertEqual(calls[1][2]["store_status"], 5)
        for notes in (None, "消すものなし"):
            calls = self.one(fixed(TOMORROW), status=4, steps=steps, notes=notes)
            self.assertEqual(len(calls), 1)

    def test_dry_run(self):
        api = FakeYahoo([yorder("10031009")])
        kikan = FakeKikan(direct={self.CNO: WAITING}, info={self.CNO: {"ship": "", "memo": "m"}})
        result = self.run_yahoo(api, kikan, steps=("direct", "notes"), dry_run=True)
        self.assertEqual(api.calls, [])
        self.assertFalse((self.dir / "sent.csv").exists())
        self.assertEqual({r["処理"] for r in result.updated}, {"direct", "notes"})
        self.assertEqual(api.listed, [1, 4, 5])


class ArgsLockTest(Base):
    def test_parse_args(self):
        self.assertEqual(up.parse_args([])["stores"], ["pandora", "pandoraplus", "lifeplaza", "yahoo"])
        o = up.parse_args(["--store", "lifeplaza", "--only", "ship", "--dry-run", "--order", "242335-1"])
        self.assertEqual((o["stores"], o["steps"], o["dry_run"], o["order"]), (["lifeplaza"], ["ship"], True, "242335-1"))
        self.assertEqual(up.parse_args([])["steps"], ["memo", "info", "thanks", "direct", "ship", "notes"])
        self.assertEqual(up.parse_args(["--only", "memo"])["steps"], ["memo"])
        for bad in (["--only", "x"], ["--store", "uptown"], ["--zzz"], ["--order"]):
            with self.assertRaises(SystemExit):
                up.parse_args(bad)

    def test_yahoo_auth_does_not_open_log(self):
        with mock.patch("yahoo_orders.reauthorize") as auth, mock.patch("amazon_ship_confirm._open_log") as log, \
                mock.patch("builtins.print"):
            self.assertEqual(up.main(["--yahoo-auth"]), 0)
            self.assertEqual(up.main(["--yahoo-auth", "--dry-run"]), 1)
            auth.side_effect = KeyboardInterrupt
            self.assertEqual(up.main(["--yahoo-auth"]), 1)
        self.assertEqual(auth.call_count, 2)
        log.assert_not_called()

    def test_lock(self):
        path = self.dir / "run.lock"
        a, b = up.Lock(path), up.Lock(path)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        a.release()
        self.assertTrue(b.acquire())
        b.release()

    def test_stale_lock_removed(self):
        path = self.dir / "run.lock"
        path.write_text("1")
        self.assertTrue(up.Lock(path).acquire(now=path.stat().st_mtime + 3 * 3600))


if __name__ == "__main__":
    unittest.main()
