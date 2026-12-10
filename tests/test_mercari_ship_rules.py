"""メルカリ出荷通知の判定の規則。外部には接続しない。"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from mercari_ship_rules import (  # noqa: E402
    ACTION_RECORD,
    ACTION_SEND,
    ACTION_SKIP,
    ACTION_WAIT,
    REASON_BAD_ORDER,
    REASON_BAD_TRACKING,
    REASON_MIXED,
    REASON_NO_ITEMS,
    REASON_ORDER_UNKNOWN,
    REASON_SHIPPING_METHOD,
    REASON_UNKNOWN_STATUS,
    STATE_CANCELLED,
    STATE_MERCARI_SHIPPED,
    STATE_SECOND_BOX,
    decide_order,
    idempotency_key,
    judge,
    mixed_decisions,
    needs_shippings,
    resolve_order_id,
)
from ship_rules import REASON_NO_CARRIER, REASON_NO_SHIP_DATE, REASON_NO_TRACKING  # noqa: E402

ORDER_ID = "2Jaah869JsAPmvQinBCTZJ"


def row(**overrides) -> dict:
    base = {
        "id": 100,
        "order_no": 202309170,
        "customer_no": "order_2Jaah869Js",
        "tw230_code": ORDER_ID + "        ",
        "carrier_cd": 3,
        "carrier_name": "ﾔﾏﾄ運輸",
        "tracking": "3604-1234-4454",
        "ship_date": date(2026, 12, 8),
        "updated": datetime(2026, 12, 8, 17, 0),
        "kubun": 120,
        "supplier_cd": None,
    }
    base.update(overrides)
    return base


def product(sku="351433", unshipped=1, method="UNDECIDED", n=1) -> dict:
    return {"productId": f"P{n}", "variantId": f"V{n}", "skuCode": sku, "unshipped": unshipped, "method": method}


def order(status="WAITING_FOR_SHIPPING", products=None) -> dict:
    return {"id": ORDER_ID, "status": status, "products": [product()] if products is None else products}


class JudgeTest(unittest.TestCase):
    def test_sendable(self):
        j = judge(row())
        self.assertIsNone(j.reason)
        self.assertEqual(j.order_key, "2Jaah869Js")
        self.assertEqual(j.tw230_code, ORDER_ID)
        self.assertEqual(j.tracking, "360412344454")

    def test_customer_number_must_start_with_order(self):
        self.assertEqual(judge(row(customer_no="a-250-1234567-1234567")).reason, REASON_BAD_ORDER)
        self.assertEqual(judge(row(customer_no="order_")).reason, REASON_BAD_ORDER)
        self.assertEqual(judge(row(customer_no=None)).reason, REASON_BAD_ORDER)

    def test_empty_ship_date_tracking_and_carrier(self):
        self.assertEqual(judge(row(ship_date=None)).reason, REASON_NO_SHIP_DATE)
        self.assertEqual(judge(row(tracking=" - ")).reason, REASON_NO_TRACKING)
        self.assertEqual(judge(row(carrier_cd=1)).reason, REASON_NO_CARRIER)
        self.assertEqual(judge(row(carrier_cd=10)).reason, REASON_NO_CARRIER)
        self.assertEqual(judge(row(carrier_cd=None)).reason, REASON_NO_CARRIER)

    def test_tracking_shape(self):
        self.assertEqual(judge(row(tracking="３６０４１２３４４４５４")).reason, REASON_BAD_TRACKING)  # 全角
        self.assertEqual(judge(row(tracking="36041234445")).reason, REASON_BAD_TRACKING)  # ヤマト 11 桁
        self.assertEqual(judge(row(carrier_cd=2, tracking="3604123444541")).reason, REASON_BAD_TRACKING)  # 佐川 13 桁
        self.assertEqual(judge(row(tracking="ABC123456789")).reason, REASON_BAD_TRACKING)
        self.assertIsNone(judge(row(carrier_cd=2, tracking="3604 1234 4454")).reason)

    def test_other_carriers_accept_any_length_of_digits(self):
        self.assertIsNone(judge(row(carrier_cd=6, tracking="12345678901")).reason)  # 福山通運 11 桁
        self.assertEqual(judge(row(carrier_cd=6, tracking="1234A")).reason, REASON_BAD_TRACKING)


class ResolveOrderTest(unittest.TestCase):
    def test_tw230_code_wins(self):
        self.assertEqual(resolve_order_id(judge(row()), []), (ORDER_ID, None))

    def test_prefix_match_when_tw230_is_missing(self):
        j = judge(row(tw230_code=None))
        self.assertEqual(resolve_order_id(j, ["2Jaah869JsXXXXXXXXXXXX", "2JaaZZZZZZYYYYYYYYYYYY"]), ("2Jaah869JsXXXXXXXXXXXX", None))

    def test_no_match_or_many_matches(self):
        j = judge(row(tw230_code=""))
        order_id, reason = resolve_order_id(j, ["2JaaZZZZZZYYYYYYYYYYYY"])
        self.assertEqual(order_id, "")
        self.assertTrue(reason.startswith(REASON_ORDER_UNKNOWN))
        order_id, reason = resolve_order_id(j, ["2Jaah869JsA", "2Jaah869JsB"])
        self.assertEqual(order_id, "")
        self.assertIn("2 件", reason)


class DecideOrderTest(unittest.TestCase):
    def test_send_unshipped_products_only(self):
        o = order(products=[product("351433", 2, n=1), product("379856", 0, n=2)])
        [d] = decide_order(o, ORDER_ID, [judge(row())])
        self.assertEqual(d.action, ACTION_SEND)
        self.assertEqual(d.order_id, ORDER_ID)
        self.assertEqual(d.products, [{"productId": "P1", "variantId": "V1", "quantity": 2}])
        self.assertEqual(d.shipping_id, "")

    def test_second_box_is_recorded_only(self):
        decisions = decide_order(order(), ORDER_ID, [judge(row(id=102)), judge(row(id=101))])
        self.assertEqual([(d.t940_id, d.action) for d in decisions], [(101, ACTION_SEND), (102, ACTION_RECORD)])
        self.assertEqual(decisions[1].state, STATE_SECOND_BOX)
        self.assertFalse(decisions[1].notify)

    def test_later_box_after_sending_is_second_box(self):
        [d] = decide_order(order(), ORDER_ID, [judge(row(id=105))], already_sent=True)
        self.assertEqual((d.action, d.state), (ACTION_RECORD, STATE_SECOND_BOX))
        [d] = decide_order(order("COMPLETED"), ORDER_ID, [judge(row(id=105))], already_sent=True)
        self.assertEqual((d.action, d.state), (ACTION_RECORD, STATE_SECOND_BOX))

    def test_shipped_by_mercari(self):
        decisions = decide_order(order("COMPLETING"), ORDER_ID, [judge(row(id=1)), judge(row(id=2))])
        self.assertEqual([d.state for d in decisions], [STATE_MERCARI_SHIPPED, STATE_SECOND_BOX])
        self.assertTrue(all(d.action == ACTION_RECORD and not d.notify for d in decisions))

    def test_cancelled_is_recorded_and_notified(self):
        for status in ("CANCELING", "CANCELED"):
            [d] = decide_order(order(status), ORDER_ID, [judge(row())])
            self.assertEqual((d.action, d.state, d.notify), (ACTION_RECORD, STATE_CANCELLED, True))

    def test_waiting_statuses(self):
        for status in ("WAITING_FOR_PAYMENT", "CREATING"):
            [d] = decide_order(order(status), ORDER_ID, [judge(row())])
            self.assertEqual(d.action, ACTION_WAIT)

    def test_unknown_status_and_missing_order(self):
        [d] = decide_order(order("SOMETHING_NEW"), ORDER_ID, [judge(row())])
        self.assertEqual((d.action, d.notify), (ACTION_SKIP, True))
        self.assertIn(REASON_UNKNOWN_STATUS, d.reason)
        self.assertIn("SOMETHING_NEW", d.reason)
        [d] = decide_order(None, ORDER_ID, [judge(row())])
        self.assertEqual((d.action, d.notify), (ACTION_SKIP, True))
        self.assertIn(REASON_ORDER_UNKNOWN, d.reason)

    def test_shipping_method_must_be_own_and_single(self):
        o = order(products=[product(n=1), product(method="MERCARI_SHIPPING_YAMATO", n=2)])
        decisions = decide_order(o, ORDER_ID, [judge(row(id=1)), judge(row(id=2))])
        self.assertTrue(all(d.action == ACTION_SKIP and d.notify for d in decisions))
        self.assertIn(REASON_SHIPPING_METHOD, decisions[0].reason)
        [d] = decide_order(order(products=[product(method="MERCARI_SHIPPING_YAMATO")]), ORDER_ID, [judge(row())])
        self.assertEqual(d.action, ACTION_SKIP)

    def test_resume_from_recorded_shipping(self):
        o = order(products=[product(unshipped=0)])
        [d] = decide_order(o, ORDER_ID, [judge(row())], resumes={100: "S1"})
        self.assertEqual((d.action, d.shipping_id, d.products), (ACTION_SEND, "S1", []))

    def test_resume_from_single_created_shipping(self):
        o = order(products=[product(unshipped=0)])
        j = judge(row())
        self.assertTrue(needs_shippings(o, [j], {}, False))
        [d] = decide_order(o, ORDER_ID, [j], created_shippings=["S9"])
        self.assertEqual((d.action, d.shipping_id), (ACTION_SEND, "S9"))

    def test_no_items_and_zero_or_many_created_shippings(self):
        o = order(products=[product(unshipped=0)])
        for created in ([], ["S1", "S2"]):
            [d] = decide_order(o, ORDER_ID, [judge(row())], created_shippings=created)
            self.assertEqual((d.action, d.reason, d.notify), (ACTION_SKIP, REASON_NO_ITEMS, True))

    def test_needs_shippings_only_when_resume_is_unknown(self):
        j = judge(row())
        self.assertFalse(needs_shippings(order(), [j], {}, False))  # 未発送がある
        empty = order(products=[product(unshipped=0)])
        self.assertFalse(needs_shippings(empty, [j], {100: "S1"}, False))  # 記録がある
        self.assertFalse(needs_shippings(empty, [j], {}, True))  # 送った注文（2箱目）
        self.assertFalse(needs_shippings(order("COMPLETED", [product(unshipped=0)]), [j], {}, False))
        self.assertFalse(needs_shippings(None, [j], {}, False))

    def test_unsendable_judgements_are_rejected(self):
        with self.assertRaises(ValueError):
            decide_order(order(), ORDER_ID, [judge(row(ship_date=None))])

    def test_mixed_order_is_not_sent(self):
        decisions = mixed_decisions([judge(row(id=2)), judge(row(id=1))], ORDER_ID)
        self.assertEqual([d.t940_id for d in decisions], [1, 2])
        self.assertTrue(all(d.action == ACTION_SKIP and d.reason == REASON_MIXED and d.notify for d in decisions))


class KeyTest(unittest.TestCase):
    def test_idempotency_key_is_fixed_per_slip(self):
        self.assertEqual(idempotency_key(202309170), "pandora-t940-202309170")
        self.assertEqual(idempotency_key("7"), idempotency_key(7))


if __name__ == "__main__":
    unittest.main()
