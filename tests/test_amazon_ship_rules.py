"""Amazon 出荷通知の判定の規則。外部には接続しない。"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))

from ship_rules import (  # noqa: E402
    ACTION_RECORD,
    ACTION_SEND,
    ACTION_SKIP,
    ACTION_WAIT,
    REASON_BAD_ORDER,
    REASON_MIXED_ITEMS,
    REASON_NO_ITEMS,
    REASON_ORDER_NOT_FOUND,
    REASON_NO_CARRIER,
    REASON_NO_SHIP_DATE,
    REASON_NO_TRACKING,
    STATE_AMAZON_SHIPPED,
    STATE_CANCELLED,
    STATE_SECOND_BOX,
    BaseLine,
    carrier_fields,
    decide_mixed_order,
    decide_order,
    is_mixed,
    mixed_items,
    package_source,
    planned_sources,
    judge,
    normalize_tracking,
    parse_order_number,
    remaining_items,
    ship_datetime,
)


def row(**overrides) -> dict:
    base = {
        "id": 36242520,
        "order_no": 1234567,
        "remark": "a-250-7969256-0795831",
        "carrier_cd": 2,
        "carrier_name": "佐川急便",
        "tracking": "3604-1234-4454",
        "ship_date": date(2026, 11, 20),
        "updated": datetime(2026, 11, 20, 18, 9),
    }
    base.update(overrides)
    return base


class OrderNumberTest(unittest.TestCase):
    def test_removes_prefix(self):
        self.assertEqual(parse_order_number("a-250-7969256-0795831"), "250-7969256-0795831")

    def test_removes_spaces_inside_and_around(self):
        self.assertEqual(parse_order_number(" a- 250-7969256-0795831　"), "250-7969256-0795831")

    def test_rejects_wrong_shapes(self):
        for remark in (
            None,
            "",
            "a-",
            "250-7969256-0795831",  # a- が無い
            "a-250-796925-0795831",  # 桁不足
            "a-25079692560795831",  # ハイフン無し
            "a-250-7969256-0795831 再送",  # 余分な文字
        ):
            with self.subTest(remark=remark):
                self.assertIsNone(parse_order_number(remark))


class TrackingTest(unittest.TestCase):
    def test_removes_hyphens_and_spaces(self):
        self.assertEqual(normalize_tracking(" 3604-1234-4454 "), "360412344454")
        self.assertEqual(normalize_tracking("3604－1234 4454"), "360412344454")

    def test_empty(self):
        self.assertEqual(normalize_tracking(None), "")
        self.assertEqual(normalize_tracking(" - "), "")


class CarrierTest(unittest.TestCase):
    def test_known_carriers(self):
        cases = {
            2: {"carrierCode": "Sagawa", "shippingMethod": "佐川急便"},
            3: {"carrierCode": "Yamato", "shippingMethod": "TA-Q-BIN"},
            4: {"carrierCode": "Yamato", "shippingMethod": "Nekopos"},
            7: {"carrierCode": "Japan Post"},
            8: {"carrierCode": "Japan Post", "shippingMethod": "レターパック"},
            9: {"carrierCode": "Seino"},
            12: {"carrierCode": "Japan Post"},
        }
        for code, expected in cases.items():
            with self.subTest(code=code):
                self.assertEqual(carrier_fields(code, "基幹の名前"), expected)

    def test_nekopos_is_taken_from_order(self):
        # ネコポスは受注（T610）の運送便に入り、送り状（T940）はヤマト（3）になっている
        self.assertEqual(carrier_fields(3, "ヤマト運輸", order_carrier_cd=4), {"carrierCode": "Yamato", "shippingMethod": "Nekopos"})
        self.assertEqual(carrier_fields(3, "ヤマト運輸", order_carrier_cd=3), {"carrierCode": "Yamato", "shippingMethod": "TA-Q-BIN"})
        self.assertEqual(carrier_fields(3, "ヤマト運輸", order_carrier_cd=None), {"carrierCode": "Yamato", "shippingMethod": "TA-Q-BIN"})
        # 受注がネコポスでも、送り状が佐川ならネコポスにしない
        self.assertEqual(carrier_fields(2, "佐川急便", order_carrier_cd=4), {"carrierCode": "Sagawa", "shippingMethod": "佐川急便"})

    def test_judge_uses_order_carrier(self):
        result = judge(row(carrier_cd=3, carrier_name="ヤマト運輸", order_carrier_cd=4))
        self.assertEqual(result.carrier, {"carrierCode": "Yamato", "shippingMethod": "Nekopos"})

    def test_other_carrier_uses_base_name(self):
        self.assertEqual(
            carrier_fields(6, " 福山通運 "),
            {"carrierCode": "Other", "carrierName": "福山通運", "shippingMethod": "福山通運"},
        )

    def test_not_sendable(self):
        self.assertIsNone(carrier_fields(1, "指定なし"))
        self.assertIsNone(carrier_fields(10, "店頭引取"))
        self.assertIsNone(carrier_fields(None, None))
        self.assertIsNone(carrier_fields(6, "  "))  # Other なのに名前が無い


class JudgeTest(unittest.TestCase):
    def test_sendable_row(self):
        result = judge(row())
        self.assertIsNone(result.reason)
        self.assertEqual(result.t940_id, 36242520)
        self.assertEqual(result.amazon_order_id, "250-7969256-0795831")
        self.assertEqual(result.tracking, "360412344454")
        self.assertEqual(result.carrier, {"carrierCode": "Sagawa", "shippingMethod": "佐川急便"})

    def test_reasons(self):
        cases = [
            (row(remark="a-250-796925-0795831"), REASON_BAD_ORDER),
            (row(ship_date=None), REASON_NO_SHIP_DATE),
            (row(tracking=" "), REASON_NO_TRACKING),
            (row(tracking=None), REASON_NO_TRACKING),
            (row(carrier_cd=1), REASON_NO_CARRIER),
            (row(carrier_cd=10), REASON_NO_CARRIER),
        ]
        for data, reason in cases:
            with self.subTest(reason=reason, data=data):
                result = judge(data)
                self.assertEqual(result.reason, reason)

    def test_bad_order_number_wins(self):
        # 注文番号が読めないと、ほかの理由があっても注文番号の誤りとして知らせる
        self.assertEqual(judge(row(remark="a-x", ship_date=None)).reason, REASON_BAD_ORDER)


JST_ORDER = datetime(2026, 11, 19, 3, 0, tzinfo=timezone.utc)  # 2026-11-19 12:00 JST
NOW = datetime(2026, 11, 25, 9, 0, tzinfo=timezone.utc)  # 2026-11-25 18:00 JST


class ShipDateTimeTest(unittest.TestCase):
    def test_same_day_uses_updated_time(self):
        value = ship_datetime(date(2026, 11, 20), datetime(2026, 11, 20, 18, 9), JST_ORDER, NOW)
        self.assertEqual(value, "2026-11-20T09:09:00Z")

    def test_other_day_uses_17_jst(self):
        value = ship_datetime(date(2026, 11, 20), datetime(2026, 11, 21, 9, 30), JST_ORDER, NOW)
        self.assertEqual(value, "2026-11-20T08:00:00Z")

    def test_missing_updated_uses_17_jst(self):
        value = ship_datetime(date(2026, 11, 20), None, JST_ORDER, NOW)
        self.assertEqual(value, "2026-11-20T08:00:00Z")

    def test_not_before_order(self):
        # 出荷日が注文日と同じで、17:00 より後に注文が入った場合
        ordered = datetime(2026, 11, 20, 10, 30, tzinfo=timezone.utc)  # 19:30 JST
        value = ship_datetime(date(2026, 11, 20), None, ordered, NOW)
        self.assertEqual(value, "2026-11-20T10:30:00Z")

    def test_not_after_now(self):
        value = ship_datetime(date(2026, 11, 25), None, JST_ORDER, datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc))
        self.assertEqual(value, "2026-11-25T04:00:00Z")

    def test_order_time_unknown(self):
        value = ship_datetime(date(2026, 11, 20), None, None, NOW)
        self.assertEqual(value, "2026-11-20T08:00:00Z")

    def test_ship_date_given_as_datetime(self):
        value = ship_datetime(datetime(2026, 11, 20), datetime(2026, 11, 20, 18, 9), JST_ORDER, NOW)
        self.assertEqual(value, "2026-11-20T09:09:00Z")

    def test_drops_fraction_of_seconds(self):
        value = ship_datetime(date(2026, 11, 20), datetime(2026, 11, 20, 18, 9, 41, 523000), JST_ORDER, NOW)
        self.assertEqual(value, "2026-11-20T09:09:41Z")


def amazon_order(status="UNSHIPPED", items=None) -> dict:
    """v2026-01-01 getOrder（includedData=FULFILLMENT）の order 部分。"""
    if items is None:
        items = [("16659683896765", 2, 0, 2)]
    return {
        "orderId": "250-7969256-0795831",
        "createdTime": "2026-11-24T08:57:41.054Z",
        "fulfillment": {"fulfillmentStatus": status},
        "orderItems": [
            {
                "orderItemId": item_id,
                "quantityOrdered": ordered,
                "product": {"sellerSku": "540849x6"},
                "fulfillment": {"quantityFulfilled": fulfilled, "quantityUnfulfilled": unfulfilled},
            }
            for item_id, ordered, fulfilled, unfulfilled in items
        ],
    }


def sendable(*ids):
    return [judge(row(id=i)) for i in ids]


class RemainingItemsTest(unittest.TestCase):
    def test_ordered_minus_fulfilled(self):
        order = amazon_order(items=[("A", 3, 1, 2), ("B", 1, 0, 1)])
        self.assertEqual(remaining_items(order), [{"orderItemId": "A", "quantity": 2}, {"orderItemId": "B", "quantity": 1}])

    def test_drops_zero(self):
        order = amazon_order(items=[("A", 2, 2, 0), ("B", 1, 0, 1)])
        self.assertEqual(remaining_items(order), [{"orderItemId": "B", "quantity": 1}])

    def test_unfulfilled_caps_quantity(self):
        # キャンセルされた数などで、未出荷数が「注文数 − 出荷済み数」より少ないとき
        order = amazon_order(items=[("A", 3, 0, 1)])
        self.assertEqual(remaining_items(order), [{"orderItemId": "A", "quantity": 1}])

    def test_missing_fulfillment_block(self):
        order = {"orderItems": [{"orderItemId": "A", "quantityOrdered": 2}]}
        self.assertEqual(remaining_items(order), [{"orderItemId": "A", "quantity": 2}])


class DecideOrderTest(unittest.TestCase):
    def test_single_box_is_sent_with_all_items(self):
        decisions = decide_order(amazon_order(items=[("A", 2, 0, 2), ("B", 1, 0, 1)]), sendable(10))
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].action, ACTION_SEND)
        self.assertEqual(decisions[0].items, [{"orderItemId": "A", "quantity": 2}, {"orderItemId": "B", "quantity": 1}])

    def test_partially_shipped_is_sent(self):
        decisions = decide_order(amazon_order("PARTIALLY_SHIPPED", [("A", 2, 2, 0), ("B", 1, 0, 1)]), sendable(10))
        self.assertEqual(decisions[0].action, ACTION_SEND)
        self.assertEqual(decisions[0].items, [{"orderItemId": "B", "quantity": 1}])

    def test_only_smallest_id_is_sent(self):
        decisions = {d.t940_id: d for d in decide_order(amazon_order(), sendable(30, 10, 20))}
        self.assertEqual(decisions[10].action, ACTION_SEND)
        for other in (20, 30):
            self.assertEqual(decisions[other].action, ACTION_RECORD)
            self.assertEqual(decisions[other].state, STATE_SECOND_BOX)
            self.assertEqual(decisions[other].items, [])

    def test_box_added_after_order_was_sent(self):
        # 前の回に1箱目を送り、後の回に2箱目が入った。Amazon 側は出荷済みになっている
        decisions = decide_order(amazon_order("SHIPPED", [("A", 2, 2, 0)]), sendable(20), already_sent=True)
        self.assertEqual((decisions[0].action, decisions[0].state), (ACTION_RECORD, STATE_SECOND_BOX))

    def test_shipped_on_amazon(self):
        decisions = decide_order(amazon_order("SHIPPED", [("A", 2, 2, 0)]), sendable(10, 20))
        self.assertEqual([(d.action, d.state) for d in decisions], [(ACTION_RECORD, STATE_AMAZON_SHIPPED)] * 2)
        self.assertFalse(any(d.notify for d in decisions))

    def test_cancelled_is_recorded_and_notified(self):
        decisions = decide_order(amazon_order("CANCELLED"), sendable(10))
        self.assertEqual((decisions[0].action, decisions[0].state), (ACTION_RECORD, STATE_CANCELLED))
        self.assertTrue(decisions[0].notify)

    def test_pending_waits(self):
        for status in ("PENDING", "PENDING_AVAILABILITY"):
            with self.subTest(status=status):
                decisions = decide_order(amazon_order(status), sendable(10))
                self.assertEqual(decisions[0].action, ACTION_WAIT)
                self.assertFalse(decisions[0].notify)

    def test_order_not_found(self):
        decisions = decide_order(None, sendable(10, 20))
        self.assertEqual([(d.action, d.reason) for d in decisions], [(ACTION_SKIP, REASON_ORDER_NOT_FOUND)] * 2)
        self.assertTrue(all(d.notify for d in decisions))

    def test_unknown_status_is_not_silently_skipped(self):
        for status in ("UNFULFILLABLE", "SOMETHING_NEW", None):
            with self.subTest(status=status):
                decisions = decide_order(amazon_order(status), sendable(10))
                self.assertEqual(decisions[0].action, ACTION_SKIP)
                self.assertTrue(decisions[0].notify)
                self.assertIn(str(status), decisions[0].reason)

    def test_no_items_left(self):
        decisions = decide_order(amazon_order("UNSHIPPED", [("A", 2, 2, 0)]), sendable(10))
        self.assertEqual((decisions[0].action, decisions[0].reason), (ACTION_SKIP, REASON_NO_ITEMS))
        self.assertTrue(decisions[0].notify)

    def test_rejects_unsendable_judgement(self):
        with self.assertRaises(ValueError):
            decide_order(amazon_order(), [judge(row(ship_date=None))])


WAREHOUSES = {120, 400, 405, 110, 150, 180, 190}
YOKOHAMA = ("warehouse", 120)
MAKER = ("direct", 5001)


def mixed_order(status="UNSHIPPED") -> dict:
    order = amazon_order(status, [("A", 2, 0, 2), ("B", 1, 0, 1), ("C", 3, 0, 3)])
    skus = {"A": "540849", "B": "123456-2", "C": "654321x6"}
    for item in order["orderItems"]:
        item["product"]["sellerSku"] = skus[item["orderItemId"]]
    return order


def box(t940_id, source):
    kind, code = source
    if kind == "warehouse":
        return judge(row(id=t940_id, kubun=code, supplier_cd=None))
    return judge(row(id=t940_id, kubun=None, supplier_cd=code))


class SourceTest(unittest.TestCase):
    def test_package_source(self):
        self.assertEqual(package_source({"kubun": 120, "supplier_cd": None}, WAREHOUSES), YOKOHAMA)
        self.assertEqual(package_source({"kubun": None, "supplier_cd": 5001}, WAREHOUSES), MAKER)
        self.assertIsNone(package_source({"kubun": 999, "supplier_cd": None}, WAREHOUSES))
        self.assertIsNone(package_source({"kubun": None, "supplier_cd": None}, WAREHOUSES))

    def test_is_mixed_only_with_direct(self):
        # 自社倉庫だけなら、倉庫が2か所でも分けない（2026-11-25 決定）
        self.assertFalse(is_mixed({YOKOHAMA}))
        self.assertFalse(is_mixed({YOKOHAMA, ("warehouse", 150)}))
        self.assertFalse(is_mixed({MAKER}))
        self.assertFalse(is_mixed(set()))
        self.assertTrue(is_mixed({YOKOHAMA, MAKER}))
        self.assertTrue(is_mixed({MAKER, ("direct", 5002)}))

    def test_planned_sources(self):
        sources = planned_sources({120: 2, 400: 0}, [5001, 5001])
        self.assertEqual(sources, {YOKOHAMA, MAKER})
        self.assertEqual(planned_sources({120: 1}, []), {YOKOHAMA})


class MixedItemsTest(unittest.TestCase):
    def test_maps_webcd_and_sums_lines(self):
        lines = [BaseLine(1, "P1", "540849", 1), BaseLine(2, "P1", "540849", 1), BaseLine(3, "P2", "123456", 1)]
        items, reason = mixed_items(mixed_order(), lines)
        self.assertIsNone(reason)
        self.assertEqual(items, [{"orderItemId": "A", "quantity": 2}, {"orderItemId": "B", "quantity": 1}])

    def test_skips_zero_and_discount_lines(self):
        lines = [BaseLine(1, "P1", "540849", 0), BaseLine(2, None, None, 1), BaseLine(3, "P2", "123456", 1)]
        items, reason = mixed_items(mixed_order(), lines)
        self.assertIsNone(reason)
        self.assertEqual(items, [{"orderItemId": "B", "quantity": 1}])

    def test_not_determined(self):
        cases = {
            "WebCD が無い": [BaseLine(1, "P9", None, 1)],
            "Amazon の明細に無い": [BaseLine(1, "P9", "999999", 1)],
            "入数違い": [BaseLine(1, "P3", "654321", 6)],
            "数量超過": [BaseLine(1, "P1", "540849", 3)],
            "明細なし": [BaseLine(1, "P1", "540849", 0)],
        }
        for name, lines in cases.items():
            with self.subTest(name=name):
                items, reason = mixed_items(mixed_order(), lines)
                self.assertEqual(items, [])
                self.assertTrue(reason)

    def test_two_amazon_items_for_one_webcd(self):
        order = mixed_order()
        order["orderItems"][1]["product"]["sellerSku"] = "540849-1"
        items, reason = mixed_items(order, [BaseLine(1, "P1", "540849", 1)])
        self.assertEqual(items, [])
        self.assertTrue(reason)


class DecideMixedOrderTest(unittest.TestCase):
    LINES = {
        YOKOHAMA: [BaseLine(1, "P1", "540849", 2)],
        MAKER: [BaseLine(2, "P2", "123456", 1)],
    }

    def test_each_box_gets_its_source_items(self):
        decisions = {d.t940_id: d for d in decide_mixed_order(mixed_order(), [box(10, YOKOHAMA), box(20, MAKER)], self.LINES, WAREHOUSES)}
        self.assertEqual((decisions[10].action, decisions[10].items), (ACTION_SEND, [{"orderItemId": "A", "quantity": 2}]))
        self.assertEqual((decisions[20].action, decisions[20].items), (ACTION_SEND, [{"orderItemId": "B", "quantity": 1}]))

    def test_second_box_of_same_source(self):
        decisions = {d.t940_id: d for d in decide_mixed_order(mixed_order(), [box(11, YOKOHAMA), box(10, YOKOHAMA)], self.LINES, WAREHOUSES)}
        self.assertEqual(decisions[10].action, ACTION_SEND)
        self.assertEqual((decisions[11].action, decisions[11].state), (ACTION_RECORD, STATE_SECOND_BOX))

    def test_source_sent_in_earlier_run(self):
        decisions = {d.t940_id: d for d in decide_mixed_order(
            mixed_order("PARTIALLY_SHIPPED"), [box(12, YOKOHAMA), box(20, MAKER)], self.LINES, WAREHOUSES, sent_sources={YOKOHAMA})}
        self.assertEqual((decisions[12].action, decisions[12].state), (ACTION_RECORD, STATE_SECOND_BOX))
        self.assertEqual(decisions[20].action, ACTION_SEND)

    def test_whole_order_skipped_when_a_source_fails(self):
        lines = {YOKOHAMA: self.LINES[YOKOHAMA], MAKER: [BaseLine(2, "P9", None, 1)]}
        decisions = decide_mixed_order(mixed_order(), [box(10, YOKOHAMA), box(20, MAKER)], lines, WAREHOUSES)
        self.assertEqual({d.action for d in decisions}, {ACTION_SKIP})
        self.assertTrue(all(d.notify and d.reason.startswith(REASON_MIXED_ITEMS) for d in decisions))

    def test_unknown_source_skips_order(self):
        decisions = decide_mixed_order(mixed_order(), [box(10, ("warehouse", 999))], self.LINES, WAREHOUSES)
        self.assertEqual(decisions[0].action, ACTION_SKIP)
        self.assertTrue(decisions[0].notify)

    def test_total_over_remaining_skips_order(self):
        lines = {YOKOHAMA: [BaseLine(1, "P1", "540849", 2)], MAKER: [BaseLine(2, "P1", "540849", 1)]}
        decisions = decide_mixed_order(mixed_order(), [box(10, YOKOHAMA), box(20, MAKER)], lines, WAREHOUSES)
        self.assertEqual({d.action for d in decisions}, {ACTION_SKIP})

    def test_status_rules_are_shared_with_single_source(self):
        decisions = decide_mixed_order(mixed_order("CANCELLED"), [box(10, YOKOHAMA)], self.LINES, WAREHOUSES)
        self.assertEqual((decisions[0].action, decisions[0].state), (ACTION_RECORD, STATE_CANCELLED))
        decisions = decide_mixed_order(None, [box(10, YOKOHAMA)], self.LINES, WAREHOUSES)
        self.assertEqual(decisions[0].reason, REASON_ORDER_NOT_FOUND)


if __name__ == "__main__":
    unittest.main()
