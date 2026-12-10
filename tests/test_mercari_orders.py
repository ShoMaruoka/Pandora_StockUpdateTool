"""メルカリの注文の読み取りと発送の 3 段階。偽の call を使い、メルカリには接続しない。"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import mercari_orders  # noqa: E402
from mercari_orders import (  # noqa: E402
    complete,
    create_shipping,
    created_shipping_ids,
    get_order,
    is_done,
    list_shippings,
    list_waiting,
    set_tracking,
)
from mercari_shops import ApiRejected  # noqa: E402

CLIENT = {"env": "sandbox"}


class FakeCall:
    """問い合わせの最初の語で答えを選ぶ。答えが例外なら投げる。"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, client, query, variables=None):
        self.calls.append((query, variables))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer, {"cost": "1", "remaining": "9999"}


class GetOrderTest(unittest.TestCase):
    def test_normalizes_products(self):
        call = FakeCall({"orderTransaction": {"id": "O1", "status": "WAITING_FOR_SHIPPING", "products": [
            {"productId": "P1", "unshippedQuantity": 2, "shippingMethod": "UNDECIDED", "variant": {"id": "V1", "skuCode": "351433"}}]}})
        order = get_order(CLIENT, "O1", call=call)
        self.assertEqual(order, {"id": "O1", "status": "WAITING_FOR_SHIPPING", "products": [
            {"productId": "P1", "variantId": "V1", "skuCode": "351433", "unshipped": 2, "method": "UNDECIDED"}]})
        self.assertEqual(call.calls[0][1], {"id": "O1"})

    def test_not_found_is_none_and_other_rejections_raise(self):
        self.assertIsNone(get_order(CLIENT, "X", call=FakeCall(ApiRejected("NOT_FOUND", "no"))))
        with self.assertRaises(ApiRejected):
            get_order(CLIENT, "X", call=FakeCall(ApiRejected("BAD_USER_INPUT", "bad")))


class ListTest(unittest.TestCase):
    def page(self, ids, has_next, cursor=""):
        return {"orderTransactions": {"edges": [{"node": {"id": i}} for i in ids],
                                      "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}}

    def test_waiting_reads_all_pages(self):
        call = FakeCall(self.page(["A", "B"], True, "c1"), self.page(["C"], False))
        self.assertEqual(list_waiting(CLIENT, call=call), ["A", "B", "C"])
        self.assertEqual([c[1]["after"] for c in call.calls], [None, "c1"])
        self.assertEqual(call.calls[0][1]["first"], 100)

    def test_waiting_stops_on_bad_cursor(self):
        with self.assertRaises(SystemExit):
            list_waiting(CLIENT, call=FakeCall(self.page(["A"], True, "")))
        with self.assertRaises(SystemExit):
            list_waiting(CLIENT, call=FakeCall(self.page(["A"], True, "c1"), self.page(["B"], True, "c1")))

    def test_shippings(self):
        call = FakeCall({"orderShippings": {"edges": [{"node": {"id": "S1", "status": "CREATED"}},
                                                      {"node": {"id": "S2", "status": "COMPLETING"}}],
                                            "pageInfo": {"hasNextPage": False}}})
        shippings = list_shippings(CLIENT, "O1", call=call)
        self.assertEqual(created_shipping_ids(shippings), ["S1"])
        self.assertTrue(is_done(shippings, "S2"))
        self.assertFalse(is_done(shippings, "S1"))
        self.assertEqual(call.calls[0][1]["id"], "O1")


class ShippingTest(unittest.TestCase):
    def test_create_sends_key_order_and_products(self):
        call = FakeCall({"createOrderShipping": {"orderShipping": {"id": "S1", "status": "CREATED"}}})
        products = [{"productId": "P1", "variantId": "V1", "quantity": 2}]
        self.assertEqual(create_shipping(CLIENT, "pandora-t940-7", "O1", products, call=call), "S1")
        self.assertEqual(call.calls[0][1], {"input": {"idempotencyKey": "pandora-t940-7", "orderTransactionId": "O1", "products": products}})

    def test_create_requires_products_and_id(self):
        with self.assertRaises(SystemExit):
            create_shipping(CLIENT, "k", "O1", [], call=FakeCall())
        with self.assertRaises(SystemExit):
            create_shipping(CLIENT, "k", "O1", [{"productId": "P"}], call=FakeCall({"createOrderShipping": {}}))

    def test_tracking_and_complete(self):
        call = FakeCall({}, {})
        set_tracking(CLIENT, "O1", "S1", "360412344454", call=call)
        complete(CLIENT, "O1", "S1", call=call)
        self.assertEqual(call.calls[0][1], {"input": {"orderTransactionId": "O1", "orderShippingId": "S1", "trackingCode": "360412344454"}})
        self.assertEqual(call.calls[1][1], {"input": {"orderTransactionId": "O1", "orderShippingId": "S1"}})


class ContractTest(unittest.TestCase):
    """新 API 群だけを使い、購入者の個人情報を読まない。"""

    def source(self) -> str:
        return Path(mercari_orders.__file__).read_text(encoding="utf-8")

    def queries(self) -> str:
        return "\n".join(v for k, v in vars(mercari_orders).items() if k.endswith(("_QUERY", "_MUTATION")))

    def test_no_old_apis(self):
        text = self.source()
        for old in ("completeOrder(", "updateShippingTrackingCode(", "cancelOrder(", "debugCreateOrder("):
            self.assertNotIn(old, text)
        self.assertIsNone(re.search(r"\borders?\s*\(", self.queries()))

    def test_no_buyer_information(self):
        text = self.queries()
        for word in ("shippingAddress", "buyer", "name", "phone", "zipCode", "address"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
