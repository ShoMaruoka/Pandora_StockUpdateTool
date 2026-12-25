"""楽天・Yahoo 注文更新の判定の規則。外部には接続しない。"""
from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import rakuten_rules as rules  # noqa: E402
from rakuten_rules import (
    RMS_MEMO_MAX,
    append_memo,  # noqa: E402
    ERROR_LIMIT,
    SUB_DONE,
    SUB_TODO,
    Slip,
    build_memo,
    decide_ship,
    decide_thanks,
    first_ship_date,
    ship_dates,
    info_shipping_date,
    is_info_target,
    order_dates_ok,
    ship_done,
    too_many_errors,
    memo_holds,
    yahoo_carrier,
    yahoo_info_change,
    yahoo_invoices,
)

TODAY = date(2026, 12, 15)


def slip(tracking="123456789012", carrier="1001", ship=TODAY, flag=0) -> Slip:
    return Slip(tracking=tracking, carrier=carrier, ship_date=ship, flag=flag)


class InfoTargetTest(unittest.TestCase):
    def test_100_without_substatus_needs_no_mark(self):
        self.assertTrue(is_info_target(100, None, ""))

    def test_300_without_substatus_needs_mark(self):
        self.assertFalse(is_info_target(300, None, "発注処理"))
        self.assertTrue(is_info_target(300, None, "■ 発注処理"))

    def test_with_substatus_is_not_target(self):
        self.assertFalse(is_info_target(100, 151422, "■"))
        self.assertFalse(is_info_target(300, 209263, "■"))

    def test_other_status_is_not_target(self):
        self.assertFalse(is_info_target(200, None, "■"))


class MemoTest(unittest.TestCase):
    def test_kikan_memo_goes_first(self):
        self.assertEqual(build_memo("一部欠品 発注処理　東京 12345　", "■ 先のメモ"), "一部欠品 発注処理　東京 12345　 ■ 先のメモ")

    def test_removes_noukimikaitou_from_current(self):
        self.assertEqual(build_memo("発注処理", "■納期未回答 X"), "発注処理 ■ X")

    def test_roman_numerals(self):
        self.assertEqual(build_memo("Ⅰ型", "ⅱ"), "1型 2")

    def test_empty_current_memo(self):
        self.assertEqual(build_memo("発注処理", ""), "発注処理 ")


class ShipDateTest(unittest.TestCase):
    def test_first_of_joined_dates(self):
        self.assertEqual(first_ship_date("2026-12-14 00:00:00.000　2026-12-15 00:00:00.000　"), date(2026, 12, 14))

    def test_blank(self):
        self.assertIsNone(first_ship_date("　"))
        self.assertIsNone(first_ship_date(""))
        self.assertIsNone(first_ship_date(None))

    def test_info_shipping_date_only_when_rms_blank(self):
        self.assertEqual(info_shipping_date("", "2026-12-14 00:00:00.000　"), "2026-12-14")
        self.assertIsNone(info_shipping_date("2026-12-10", "2026-12-14 00:00:00.000　"))
        self.assertIsNone(info_shipping_date("", "　"))


class ShipDoneTest(unittest.TestCase):
    def test_single_normal_slip_is_done(self):
        self.assertTrue(ship_done([slip()], multi_warehouse=False))

    def test_exceptions_are_todo(self):
        self.assertFalse(ship_done([slip(), slip("2")], multi_warehouse=False))
        self.assertFalse(ship_done([slip(carrier="1000")], multi_warehouse=False))
        self.assertFalse(ship_done([slip(flag=1)], multi_warehouse=False))
        self.assertFalse(ship_done([slip()], multi_warehouse=True))
        self.assertFalse(ship_done([], multi_warehouse=False))


class MemoHoldTest(unittest.TestCase):
    def test_marks(self):
        self.assertTrue(memo_holds("発注処理 Msg 確認"))
        self.assertTrue(memo_holds("※ギフト"))
        self.assertFalse(memo_holds("発注処理 ■"))
        self.assertFalse(memo_holds(""))
        self.assertFalse(memo_holds(None))


class ThanksTest(unittest.TestCase):
    def test_today_slip_sends_and_done(self):
        d = decide_thanks([slip()], TODAY, multi_warehouse=False, sent=set())
        self.assertEqual(d.substatus, SUB_DONE)
        self.assertEqual([s.tracking for s in d.send], ["123456789012"])

    def test_today_slip_with_exception_sends_and_todo(self):
        d = decide_thanks([slip(), slip("2")], TODAY, multi_warehouse=False, sent=set())
        self.assertEqual(d.substatus, SUB_TODO)
        self.assertEqual(len(d.send), 2)

    def test_old_slip_only_does_nothing(self):
        """出荷日が今日でない（送り状は前の日）→ 何もしない（サンクス【未】のまま。2026-12-15 丸岡さん）。"""
        d = decide_thanks([slip(ship=date(2026, 12, 14))], TODAY, multi_warehouse=False, sent=set())
        self.assertIsNone(d.substatus)
        self.assertEqual(d.send, [])

    def test_no_slip_not_shipping_today_does_nothing(self):
        d = decide_thanks([], TODAY, multi_warehouse=False, sent=set())
        self.assertIsNone(d.substatus)
        self.assertEqual(d.send, [])

    def test_shipping_today_without_tracking_is_todo(self):
        """出荷日が今日で、送り状番号が入っていない → 【未】（送らない）。"""
        d = decide_thanks([], TODAY, multi_warehouse=False, sent=set(), shipping_today=True)
        self.assertEqual(d.substatus, SUB_TODO)
        self.assertEqual(d.send, [])

    def test_ship_dates_all(self):
        self.assertEqual(ship_dates("2026-12-14 00:00:00.000　2026-12-15 00:00:00.000　"),
                         [date(2026, 12, 14), date(2026, 12, 15)])
        self.assertEqual(ship_dates(""), [])
        self.assertEqual(ship_dates(None), [])

    def test_already_sent_slip_not_resent(self):
        d = decide_thanks([slip()], TODAY, multi_warehouse=False, sent={"123456789012"})
        self.assertEqual(d.send, [])
        self.assertEqual(d.substatus, SUB_DONE)


class ShipTest(unittest.TestCase):
    def test_no_slip_does_nothing(self):
        d = decide_ship([], multi_warehouse=False, sent=set())
        self.assertIsNone(d.substatus)
        self.assertEqual(d.send, [])

    def test_sends_and_done(self):
        d = decide_ship([slip(ship=date(2026, 12, 10))], multi_warehouse=False, sent=set())
        self.assertEqual(d.substatus, SUB_DONE)
        self.assertEqual(len(d.send), 1)

    def test_exception_sends_and_todo(self):
        d = decide_ship([slip(carrier="1000")], multi_warehouse=False, sent=set())
        self.assertEqual(d.substatus, SUB_TODO)
        self.assertEqual(len(d.send), 1)

    def test_all_sent_and_todo_does_nothing(self):
        d = decide_ship([slip(), slip("2")], multi_warehouse=False, sent={"123456789012", "2"})
        self.assertEqual(d.send, [])
        self.assertIsNone(d.substatus)

    def test_all_sent_but_done_now_sets_done(self):
        # 前の回に送ったが【済】にする前に止まった
        d = decide_ship([slip()], multi_warehouse=False, sent={"123456789012"})
        self.assertEqual(d.send, [])
        self.assertEqual(d.substatus, SUB_DONE)

    def test_changed_tracking_is_not_sent(self):
        d = decide_ship([slip("999")], multi_warehouse=False, sent={"123456789012"})
        self.assertTrue(d.changed)
        self.assertEqual(d.send, [])
        self.assertIsNone(d.substatus)

    def test_tracking_spaces_are_stripped(self):
        d = decide_ship([slip(" 123456789012 ")], multi_warehouse=False, sent={"123456789012"})
        self.assertFalse(d.changed)


class OrderDatesTest(unittest.TestCase):
    def test_within_window(self):
        self.assertTrue(order_dates_ok([date(2026, 12, 10), date(2026, 12, 12)], date(2026, 12, 12), TODAY))

    def test_old_order_mixed(self):
        self.assertFalse(order_dates_ok([date(2025, 3, 1), date(2026, 12, 12)], date(2026, 12, 12), TODAY))

    def test_no_order(self):
        self.assertFalse(order_dates_ok([], date(2026, 12, 12), TODAY))


class YahooTest(unittest.TestCase):
    def test_carrier_mapping_keeps_four(self):
        for code in ("1001", "1002", "1006", "1004"):
            self.assertEqual(yahoo_carrier(code), code)
        self.assertEqual(yahoo_carrier("1003"), "1000")
        self.assertEqual(yahoo_carrier("1000"), "1000")
        self.assertEqual(yahoo_carrier(""), "1000")

    def test_two_invoices_same_carrier(self):
        send, rest = yahoo_invoices([slip("1"), slip("2"), slip("3")])
        self.assertEqual([s.tracking for s in send], ["1", "2"])
        self.assertEqual([s.tracking for s in rest], ["3"])

    def test_second_with_other_carrier_is_left(self):
        send, rest = yahoo_invoices([slip("1", carrier="1001"), slip("2", carrier="1002")])
        self.assertEqual([s.tracking for s in send], ["1"])
        self.assertEqual([s.tracking for s in rest], ["2"])

    def test_carrier_compared_after_mapping(self):
        send, rest = yahoo_invoices([slip("1", carrier="1003"), slip("2", carrier="1000")])
        self.assertEqual(len(send), 2)
        self.assertEqual(rest, [])

    def test_info_change_today(self):
        c = yahoo_info_change(date(2026, 12, 15), TODAY)
        self.assertEqual(c.ship_date, "20261215")
        self.assertEqual(c.store_status, 5)
        self.assertTrue(c.ship_status_change)

    def test_info_change_other_day(self):
        c = yahoo_info_change(date(2026, 12, 18), TODAY)
        self.assertEqual(c.ship_date, "20261218")
        self.assertIsNone(c.store_status)
        self.assertFalse(c.ship_status_change)

    def test_info_change_no_date(self):
        self.assertIsNone(yahoo_info_change(None, TODAY))


class ErrorLimitTest(unittest.TestCase):
    def test_limit(self):
        self.assertEqual(ERROR_LIMIT, 20)
        self.assertFalse(too_many_errors(20))
        self.assertTrue(too_many_errors(21))


class AppendMemoTest(unittest.TestCase):
    """注残警告のメモを後ろに足す（No.51）。"""

    def test_appends_with_full_width_space(self):
        self.assertEqual(append_memo(" 大阪第１ 202514260　 ■", "欠品のため直送"), " 大阪第１ 202514260　 ■　欠品のため直送")

    def test_empty_current(self):
        self.assertEqual(append_memo("", " 欠品 "), "欠品")
        self.assertEqual(append_memo(None, "欠品"), "欠品")

    def test_already_appended_is_unchanged(self):
        self.assertEqual(append_memo("■　欠品", "欠品"), "■　欠品")

    def test_machine_dependent_chars_replaced(self):
        self.assertEqual(append_memo("", "Ⅱ型に変更"), "2型に変更")

    def test_limit(self):
        self.assertEqual(len(append_memo("a" * 995, "bcde")), RMS_MEMO_MAX)
        self.assertIsNone(append_memo("a" * 996, "bcde"))


def line(no=1, ship=date(2026, 12, 20), direct=1, stock=0, incoming=0, short=0, tanto=True, nouhin=False):
    return rules.OrderLine(no, ship, direct, stock, incoming, short, tanto, nouhin)


class DirectStateTest(unittest.TestCase):
    def test_fixed_by_either_check(self):
        for checks in ({"tanto": True}, {"tanto": False, "nouhin": True}):
            state = rules.direct_state([line(**checks)])
            self.assertEqual((state.kind, state.ship_date), (rules.DIRECT_FIXED, date(2026, 12, 20)))

    def test_waiting_hides_provisional_ship_date(self):
        # 未回答の受注にも仮の出荷日が入っている。外へ出さない
        state = rules.direct_state([line(tanto=False)])
        self.assertEqual((state.kind, state.ship_date), (rules.DIRECT_WAITING, None))

    def test_one_waiting_line_makes_order_waiting(self):
        self.assertEqual(rules.direct_state([line(), line(tanto=False)]).kind, rules.DIRECT_WAITING)

    def test_lines_without_quantity_are_ignored(self):
        self.assertEqual(rules.direct_state([line(), line(direct=0, tanto=False)]).kind, rules.DIRECT_FIXED)

    def test_other(self):
        cases = {
            "受注なし": [],
            "在庫品": [line(direct=0, stock=1)],
            "混在": [line(), line(direct=0, stock=1)],
            "入庫予定あり": [line(), line(direct=0, incoming=1)],
            "欠品あり": [line(), line(direct=0, short=1)],
            "受注番号 2 件": [line(1), line(2)],
            "明細の無い 2 件目": [line(1), line(2, direct=0)],
        }
        for name, lines in cases.items():
            state = rules.direct_state(lines)
            self.assertEqual((state.kind, state.ship_date), (rules.DIRECT_OTHER, None), name)


class DirectMoveTest(unittest.TestCase):
    TODAY = date(2026, 12, 21)

    def move(self, place, kind, ship=None):
        return rules.direct_move(place, rules.DirectState(kind, ship), self.TODAY)

    def test_table(self):
        past, today, future = date(2026, 12, 20), self.TODAY, date(2026, 12, 22)
        fixed, waiting = rules.DIRECT_FIXED, rules.DIRECT_WAITING
        t, m, w = rules.PLACE_THANKS, rules.PLACE_MAKER, rules.PLACE_WAIT
        cases = [
            (t, waiting, None, rules.MOVE_MAKER),
            (t, fixed, future, rules.MOVE_DATE),
            (t, fixed, today, rules.MOVE_SHIP),
            (t, fixed, past, rules.MOVE_SHIP),
            (m, waiting, None, None),
            (m, fixed, future, rules.MOVE_THANKS),
            (m, fixed, today, rules.MOVE_THANKS),
            (m, fixed, past, rules.MOVE_THANKS),
            (w, waiting, None, None),
            (w, fixed, future, None),
            (w, fixed, today, rules.MOVE_SHIP),
            (w, fixed, past, rules.MOVE_SHIP),
        ]
        for place, kind, ship, expected in cases:
            self.assertEqual(self.move(place, kind, ship), expected, (place, kind, ship))

    def test_no_ship_date_or_other_does_nothing(self):
        for place in (rules.PLACE_THANKS, rules.PLACE_MAKER, rules.PLACE_WAIT):
            self.assertIsNone(self.move(place, rules.DIRECT_FIXED))
            self.assertIsNone(self.move(place, rules.DIRECT_OTHER))

    def test_provisional_date_never_ships(self):
        for day in (date(2026, 12, 1), self.TODAY):
            state = rules.direct_state([line(ship=day, tanto=False)])
            self.assertEqual(rules.direct_move(rules.PLACE_THANKS, state, self.TODAY), rules.MOVE_MAKER)
            self.assertIsNone(rules.direct_move(rules.PLACE_WAIT, state, self.TODAY))
            self.assertIsNone(rules.direct_move(rules.PLACE_MAKER, state, self.TODAY))


class DirectHelperTest(unittest.TestCase):
    def test_remove_waiting_word_keeps_supplier(self):
        self.assertEqual(rules.remove_waiting("納期未回答　仕入先A 1234567 ■"), "仕入先A 1234567 ■")
        self.assertEqual(rules.remove_waiting("ネコポス納期未回答　A　納期未回答　B"), "ネコポスA　B")
        self.assertEqual(rules.remove_waiting("変えない"), "変えない")

    def test_fill_ship_date_only_when_blank(self):
        a, b = Slip("1", "1001", None), Slip("2", "1001", date(2026, 12, 1))
        filled = rules.fill_ship_date([a, b], date(2026, 12, 20))
        self.assertEqual([s.ship_date for s in filled], [date(2026, 12, 20), date(2026, 12, 1)])

    def test_foreign_numbers(self):
        slips = [Slip("1111 2222", "1001", None)]
        self.assertEqual(rules.foreign_numbers(["", "11112222"], slips), [])
        self.assertEqual(rules.foreign_numbers(["11112222", "9999"], slips), ["9999"])
        self.assertEqual(rules.foreign_numbers(["9999"], []), ["9999"])


class LateShippingDateTest(unittest.TestCase):
    def test_table(self):
        today = date(2026, 12, 25)
        for rms, ship, moving, expected in (
            ("", "2026-12-26 00:00:00.000　", False, "2026-12-26"),
            ("", "2026-12-26", True, "2026-12-26"),
            ("", "2026-12-25", False, None),
            ("", "2026-12-25", True, "2026-12-25"),
            ("", "2026-12-24", True, None),
            ("", "", True, None),
            ("2026-12-27", "2026-12-26", True, None),
        ):
            self.assertEqual(rules.late_shipping_date(rms, ship, today, moving=moving), expected, (rms, ship, moving))


if __name__ == "__main__":
    unittest.main()
