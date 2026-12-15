"""楽天 RMS の呼び出し。外部には接続しない。"""
from __future__ import annotations

import base64
import json
import sys
import unittest
import urllib.error
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from rakuten_rms import (  # noqa: E402
    GET_ORDER_VERSION,
    NO_SUBSTATUS,
    Rms,
    RmsOrderError,
    RmsStop,
    Shipping,
    auth_header,
    parse_order,
)

SECRET, KEY = "SP_secret_123", "SL_key_456"
OK = {"MessageModelList": [{"messageType": "INFO", "messageCode": "OK", "message": "ok"}]}


class FakeSend:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append({"method": method, "url": url, "headers": headers, "body": json.loads(body) if body else None})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, data = item
        return status, json.dumps(data).encode("utf-8")


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def rms(responses):
    send = FakeSend(responses)
    clock = Clock()
    return Rms(SECRET, KEY, send=send, sleep=clock.sleep, clock=clock.clock), send, clock


ORDER_JSON = {
    "orderNumber": "210619-20261215-0300827268",
    "orderProgress": 300,
    "subStatusId": 188822,
    "orderDatetime": "2026-12-15T10:43:11+0900",
    "deliveryDate": None,
    "memo": "■ 発注処理",
    "PackageModelList": [{
        "basketId": 4546167442,
        "ShippingModelList": [{"shippingDetailId": 4445984993, "shippingNumber": None, "deliveryCompany": "1000", "shippingDate": "2026-12-15"}],
    }],
}


class AuthTest(unittest.TestCase):
    def test_header(self):
        expected = "ESA " + base64.b64encode(f"{SECRET}:{KEY}".encode()).decode()
        self.assertEqual(auth_header(SECRET, KEY), expected)

    def test_401_stops_without_retry_and_hides_secrets(self):
        r, send, clock = rms([(401, {"Results": {"errorCode": "ES01-01", "message": f"bad {KEY} {SECRET}"}})])
        with self.assertRaises(RmsStop) as cm:
            r.update_substatus("x", 1)
        self.assertEqual(len(send.calls), 1)
        self.assertNotIn(KEY, str(cm.exception))
        self.assertNotIn(SECRET, str(cm.exception))
        self.assertIn("ES01-01", str(cm.exception))


class RetryTest(unittest.TestCase):
    def test_503_retried_once_then_ok(self):
        r, send, clock = rms([(503, {}), (200, OK)])
        r.update_substatus("x", 1)
        self.assertEqual(len(send.calls), 2)
        self.assertIn(10.0, clock.sleeps)

    def test_503_twice_stops(self):
        r, send, _ = rms([(503, {}), (503, {})])
        with self.assertRaises(RmsStop):
            r.update_substatus("x", 1)

    def test_network_error_retried_then_stops(self):
        r, send, _ = rms([urllib.error.URLError("down"), urllib.error.URLError("down")])
        with self.assertRaises(RmsStop):
            r.update_substatus("x", 1)
        self.assertEqual(len(send.calls), 2)

    def test_429_also_retried(self):
        r, send, _ = rms([(429, {}), (200, OK)])
        r.update_substatus("x", 1)
        self.assertEqual(len(send.calls), 2)

    def test_interval_between_calls(self):
        r, send, clock = rms([(200, OK), (200, OK)])
        r.update_substatus("a", 1)
        r.update_substatus("b", 1)
        self.assertEqual(clock.sleeps, [1.0])


class OrderErrorTest(unittest.TestCase):
    def test_400_is_order_error_for_updates(self):
        r, _, _ = rms([(400, {"MessageModelList": [{"messageType": "ERROR", "messageCode": "ORDER_EXT_API_X", "message": "bad"}]})])
        with self.assertRaises(RmsOrderError) as cm:
            r.update_memo("x", "m")
        self.assertIn("ORDER_EXT_API_X", str(cm.exception))

    def test_error_message_in_200_is_order_error(self):
        r, _, _ = rms([(200, {"MessageModelList": [{"messageType": "ERROR", "messageCode": "E1", "message": "ng"}]})])
        with self.assertRaises(RmsOrderError):
            r.update_substatus("x", 1)

    def test_400_on_search_stops(self):
        r, _, _ = rms([(400, {"MessageModelList": [{"messageType": "ERROR", "messageCode": "E", "message": "bad"}]})])
        with self.assertRaises(RmsStop):
            r.search_orders([300], [NO_SUBSTATUS], datetime(2026, 11, 15), datetime(2026, 12, 15))


class ReadTest(unittest.TestCase):
    def test_search_pages(self):
        r, send, _ = rms([
            (200, {"orderNumberList": ["a", "b"], "PaginationResponseModel": {"totalPages": 2}}),
            (200, {"orderNumberList": ["c"], "PaginationResponseModel": {"totalPages": 2}}),
        ])
        numbers = r.search_orders([100, 300], [NO_SUBSTATUS], datetime(2026, 11, 15, 0, 0), datetime(2026, 12, 15, 9, 30))
        self.assertEqual(numbers, ["a", "b", "c"])
        body = send.calls[0]["body"]
        self.assertTrue(send.calls[0]["url"].endswith("/es/2.0/order/searchOrder/"))
        self.assertEqual(body["orderProgressList"], [100, 300])
        self.assertEqual(body["subStatusIdList"], [-1])
        self.assertEqual(body["startDatetime"], "2026-11-15T00:00:00+0900")
        self.assertEqual(body["endDatetime"], "2026-12-15T09:30:00+0900")
        self.assertEqual(send.calls[1]["body"]["PaginationRequestModel"]["requestPage"], 2)

    def test_search_empty(self):
        r, _, _ = rms([(200, {"orderNumberList": None, "PaginationResponseModel": None})])
        self.assertEqual(r.search_orders([300], [1], datetime(2026, 12, 1), datetime(2026, 12, 15)), [])

    def test_get_orders_chunks_and_parses(self):
        numbers = [f"n{i}" for i in range(101)]
        r, send, _ = rms([(200, {"OrderModelList": [ORDER_JSON]}), (200, {"OrderModelList": []})])
        orders = r.get_orders(numbers)
        self.assertEqual(len(send.calls), 2)
        self.assertEqual(len(send.calls[0]["body"]["orderNumberList"]), 100)
        self.assertEqual(send.calls[0]["body"]["version"], GET_ORDER_VERSION)
        o = orders[0]
        self.assertEqual(o.progress, 300)
        self.assertEqual(o.substatus_id, 188822)
        self.assertEqual(o.order_date, date(2026, 12, 15))
        self.assertEqual(o.memo, "■ 発注処理")
        self.assertEqual(o.packages[0].basket_id, 4546167442)
        self.assertEqual(o.packages[0].shippings[0].detail_id, 4445984993)
        self.assertEqual(o.packages[0].shippings[0].number, "")
        self.assertEqual(o.shipping_date, "2026-12-15")

    def test_parse_order_without_packages(self):
        o = parse_order({"orderNumber": "x", "orderProgress": 100, "subStatusId": None})
        self.assertIsNone(o.substatus_id)
        self.assertEqual(o.shipping_date, "")

    def test_license_expiry(self):
        r, send, _ = rms([(200, {"expiryDate": "2027-02-24T23:59:59"})])
        self.assertEqual(r.license_expiry(), datetime(2027, 2, 24, 23, 59, 59))
        self.assertEqual(send.calls[0]["method"], "GET")
        self.assertIn("license-key/expiry-date?licenseKey=SL_key_456", send.calls[0]["url"])


class UpdateTest(unittest.TestCase):
    def test_update_shipping_existing_and_added(self):
        r, send, _ = rms([(200, OK)])
        r.update_shipping("o1", 4546167442, [
            Shipping(4445984993, "123456789012", "1001", "2026-12-15"),
            Shipping(None, "223456789012", "1001", "2026-12-15"),
        ])
        body = send.calls[0]["body"]
        models = body["OrderShippingModelList"][0]["BasketidModelList"][0]["ShippingModelList"]
        self.assertEqual(body["OrderShippingModelList"][0]["orderNumber"], "o1")
        self.assertEqual(models[0], {"deliveryCompany": "1001", "shippingDetailId": 4445984993, "shippingNumber": "123456789012", "shippingDate": "2026-12-15"})
        self.assertEqual(models[1], {"deliveryCompany": "1001", "shippingNumber": "223456789012", "shippingDate": "2026-12-15"})

    def test_update_shipping_date_only(self):
        r, send, _ = rms([(200, OK)])
        r.update_shipping("o1", 1, [Shipping(9, "", "", "2026-12-16")])
        model = send.calls[0]["body"]["OrderShippingModelList"][0]["BasketidModelList"][0]["ShippingModelList"][0]
        self.assertEqual(model, {"deliveryCompany": "1000", "shippingDetailId": 9, "shippingDate": "2026-12-16"})

    def test_update_memo(self):
        r, send, _ = rms([(200, OK), (200, OK)])
        r.update_memo("o1", "発注処理 ■")
        self.assertEqual(send.calls[0]["body"], {"orderNumber": "o1", "memo": "発注処理 ■"})
        r.update_memo("o1", "m", "2026-12-20")
        self.assertEqual(send.calls[1]["body"]["deliveryDate"], "2026-12-20")

    def test_update_substatus(self):
        r, send, _ = rms([(200, OK)])
        r.update_substatus("o1", 188812)
        self.assertEqual(send.calls[0]["body"], {"subStatusId": 188812, "orderNumberList": ["o1"]})
        self.assertTrue(send.calls[0]["url"].endswith("/updateOrderSubStatus/"))


if __name__ == "__main__":
    unittest.main()
