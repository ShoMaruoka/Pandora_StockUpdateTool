"""楽天・Yahoo 注文更新の本体。RMS・Yahoo・基幹・Chatwork には接続しない。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import rakuten_order_update as up  # noqa: E402
from rakuten_rms import Order, Package, RmsOrderError, RmsStop, Shipping  # noqa: E402
from rakuten_rules import Slip  # noqa: E402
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
    def __init__(self, info=None, slips=None, multi=None, dates=None):
        self._info = info or {}
        self._slips = slips or {}
        self._multi = multi or {}
        self._dates = dates or {}

    def order_dates(self, cno):
        return self._dates.get(cno, [TODAY])

    def info(self, cno):
        return self._info.get(cno)

    def slips(self, cno):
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

    def test_thanks_not_shipping_today_does_nothing(self):
        """出荷日が今日でない注文はサンクス【未】のまま（2026-12-15 丸岡さん。0226527501 の件）。"""
        o = rorder("0000000004", sub=PANDORA.substatus_thanks)
        rms = FakeRms({(300, PANDORA.substatus_thanks): [o.number]}, [o])
        kikan = FakeKikan(info={"0000000004": {"ship": "2026-12-16 00:00:00.000　", "memo": ""}})
        result = self.run_rakuten(rms, kikan, steps=["thanks"])
        self.assertEqual(rms.calls, [])
        self.assertEqual(result.updated, [])
        self.assertEqual(result.todo, [])

    def test_thanks_shipping_today_without_tracking_goes_todo(self):
        o = rorder("0000000004", sub=PANDORA.substatus_thanks)
        rms = FakeRms({(300, PANDORA.substatus_thanks): [o.number]}, [o])
        kikan = FakeKikan(info={"0000000004": {"ship": "2026-12-15 00:00:00.000　", "memo": ""}})
        self.run_rakuten(rms, kikan, steps=["thanks"])
        self.assertEqual(rms.calls, [("substatus", o.number, PANDORA.substatus_ship_todo)])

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

class FakeYahoo:
    def __init__(self, orders):
        self.orders = orders
        self.calls = []

    def list_orders(self, status, start, end):
        return list(self.orders)

    def change_order(self, order_id, **kw):
        self.calls.append(("change", order_id, kw))

    def ship_status_processing(self, order_id):
        self.calls.append(("status", order_id))


def yorder(n, invoices=()):
    return YahooOrder(f"pandora-{n}", datetime(2026, 12, 14, 20, 0), 1, None, "1000", invoices)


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


class ArgsLockTest(Base):
    def test_parse_args(self):
        self.assertEqual(up.parse_args([])["stores"], ["pandora", "pandoraplus", "lifeplaza", "yahoo"])
        o = up.parse_args(["--store", "lifeplaza", "--only", "ship", "--dry-run", "--order", "242335-1"])
        self.assertEqual((o["stores"], o["steps"], o["dry_run"], o["order"]), (["lifeplaza"], ["ship"], True, "242335-1"))
        self.assertEqual(up.parse_args([])["steps"], ["memo", "info", "thanks", "ship"])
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
