"""Amazon の注文の読み取りと出荷通知。Amazon には接続しない。"""
from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from amazon_orders import (  # noqa: E402
    CONFIRM_INTERVAL,
    GET_ORDER_INTERVAL,
    OrdersClient,
    OrdersError,
    shipment_body,
)

STORE = {
    "client_id": "CLIENT-ID-123",
    "client_secret": "SECRET-456",
    "refresh_token": "REFRESH-789",
    "seller_id": "SELLER-000",
    "access_token": "ACCESS-TOKEN-abc",
}


class Response:
    def __init__(self, status, body=b""):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def http_error(code, payload):
    body = json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload
    return HTTPError("https://example.invalid", code, "error", {}, io.BytesIO(body))


class FakeOpener:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def client(*outcomes):
    opener = FakeOpener(*outcomes)
    clock = Clock()
    refreshed = []
    c = OrdersClient(dict(STORE), opener=opener, sleep=clock.sleep, clock=clock.time,
                     refresh=lambda store: refreshed.append(True) or store.update(access_token="NEW-TOKEN"))
    return c, opener, clock, refreshed


ORDER = {"order": {"orderId": "250-7969256-0795831", "fulfillment": {"fulfillmentStatus": "UNSHIPPED"}, "orderItems": []}}


class GetOrderTest(unittest.TestCase):
    def test_reads_order_without_personal_data(self):
        c, opener, _, _ = client(Response(200, json.dumps(ORDER).encode()))
        self.assertEqual(c.get_order("250-7969256-0795831"), ORDER["order"])
        url = urlparse(opener.requests[0].full_url)
        self.assertEqual(url.path, "/orders/2026-01-01/orders/250-7969256-0795831")
        included = parse_qs(url.query)["includedData"][0].split(",")
        self.assertIn("FULFILLMENT", included)
        self.assertNotIn("BUYER", included)
        self.assertNotIn("RECIPIENT", included)
        self.assertEqual(opener.requests[0].get_method(), "GET")
        self.assertEqual(opener.requests[0].get_header("X-amz-access-token"), "ACCESS-TOKEN-abc")

    def test_not_found_is_none(self):
        c, _, _, _ = client(http_error(404, {"errors": [{"code": "NotFound", "message": "Order not found"}]}))
        self.assertIsNone(c.get_order("250-0000000-0000000"))

    def test_retries_429_then_succeeds(self):
        c, opener, clock, _ = client(http_error(429, {}), http_error(429, {}), Response(200, json.dumps(ORDER).encode()))
        self.assertEqual(c.get_order("250-7969256-0795831"), ORDER["order"])
        self.assertEqual(len(opener.requests), 3)
        self.assertEqual(clock.sleeps[:2], [2, 5])

    def test_other_errors_raise_with_secrets_hidden(self):
        c, _, _, _ = client(http_error(403, {"errors": [{"code": "Unauthorized", "message": "token ACCESS-TOKEN-abc seller SELLER-000"}]}))
        with self.assertRaises(OrdersError) as caught:
            c.get_order("250-7969256-0795831")
        self.assertEqual(caught.exception.status, 403)
        self.assertNotIn("ACCESS-TOKEN-abc", str(caught.exception))
        self.assertNotIn("SELLER-000", str(caught.exception))
        self.assertIn("Unauthorized", str(caught.exception))

    def test_network_error_raises(self):
        c, _, _, _ = client(URLError("timed out"))
        with self.assertRaises(OrdersError) as caught:
            c.get_order("250-7969256-0795831")
        self.assertEqual(caught.exception.status, 0)

    def test_spaces_calls(self):
        c, _, clock, _ = client(Response(200, json.dumps(ORDER).encode()), Response(200, json.dumps(ORDER).encode()))
        c.get_order("250-7969256-0795831")
        c.get_order("250-7969256-0795831")
        self.assertEqual(clock.sleeps, [GET_ORDER_INTERVAL])

    def test_refreshes_old_token(self):
        c, opener, clock, refreshed = client(Response(200, json.dumps(ORDER).encode()))
        clock.now += 51 * 60
        c.get_order("250-7969256-0795831")
        self.assertEqual(refreshed, [True])
        self.assertEqual(opener.requests[0].get_header("X-amz-access-token"), "NEW-TOKEN")


BODY = shipment_body(
    36242520,
    {"carrierCode": "Sagawa", "shippingMethod": "佐川急便"},
    "360412344454",
    "2026-11-20T09:09:00Z",
    [{"orderItemId": "16659683896765", "quantity": 2}],
)


class ShipmentBodyTest(unittest.TestCase):
    def test_contract(self):
        self.assertEqual(BODY, {
            "marketplaceId": "A1VC38T7YXB528",
            "packageDetail": {
                "packageReferenceId": "36242520",
                "carrierCode": "Sagawa",
                "shippingMethod": "佐川急便",
                "trackingNumber": "360412344454",
                "shipDate": "2026-11-20T09:09:00Z",
                "orderItems": [{"orderItemId": "16659683896765", "quantity": 2}],
            },
        })
        self.assertIsInstance(BODY["packageDetail"]["packageReferenceId"], str)

    def test_other_carrier_has_name(self):
        body = shipment_body(1, {"carrierCode": "Other", "carrierName": "福山通運", "shippingMethod": "福山通運"}, "1", "2026-11-20T08:00:00Z", [])
        self.assertEqual(body["packageDetail"]["carrierName"], "福山通運")


class ConfirmShipmentTest(unittest.TestCase):
    def test_success_is_204(self):
        c, opener, _, _ = client(Response(204))
        result = c.confirm_shipment("250-7969256-0795831", BODY)
        self.assertEqual((result.status, result.ok), (204, True))
        request = opener.requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(urlparse(request.full_url).path, "/orders/v0/orders/250-7969256-0795831/shipmentConfirmation")
        self.assertEqual(json.loads(request.data.decode("utf-8")), BODY)

    def test_error_returns_status_and_reason(self):
        for code in (400, 401, 403, 404, 500, 503):
            with self.subTest(code=code):
                c, _, _, _ = client(http_error(code, {"errors": [{"code": "InvalidInput", "message": "bad carrier SECRET-456"}]}))
                result = c.confirm_shipment("250-7969256-0795831", BODY)
                self.assertEqual((result.status, result.ok), (code, False))
                self.assertIn("InvalidInput", result.reason)
                self.assertNotIn("SECRET-456", result.reason)

    def test_non_json_error_body(self):
        c, _, _, _ = client(http_error(503, b"<html>Service Unavailable</html>"))
        result = c.confirm_shipment("250-7969256-0795831", BODY)
        self.assertEqual(result.status, 503)
        self.assertTrue(result.reason)

    def test_429_retries_then_gives_up(self):
        c, opener, clock, _ = client(http_error(429, {}), http_error(429, {}), http_error(429, {}), http_error(429, {}))
        result = c.confirm_shipment("250-7969256-0795831", BODY)
        self.assertEqual(result.status, 429)
        self.assertEqual(len(opener.requests), 4)
        self.assertEqual(clock.sleeps, [2, 5, 10])

    def test_network_error_is_status_0(self):
        c, _, _, _ = client(URLError("connection reset"))
        result = c.confirm_shipment("250-7969256-0795831", BODY)
        self.assertEqual((result.status, result.ok), (0, False))

    def test_spaces_calls(self):
        c, _, clock, _ = client(Response(204), Response(204))
        c.confirm_shipment("250-7969256-0795831", BODY)
        c.confirm_shipment("250-7969256-0795831", BODY)
        self.assertEqual(clock.sleeps, [CONFIRM_INTERVAL])


if __name__ == "__main__":
    unittest.main()
