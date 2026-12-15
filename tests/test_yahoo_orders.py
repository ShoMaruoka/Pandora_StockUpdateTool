"""Yahoo の注文 API。外部には接続しない。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import yahoo_orders as y  # noqa: E402

CONFIG = {"client_id": "CID_abc", "client_secret": "CSEC_def", "refresh_token": "RT_old", "seller_id": "pandora"}
TOKEN_OK = (200, json.dumps({"access_token": "AT_123", "expires_in": 3600}).encode())
OK_XML = b'<?xml version="1.0" encoding="UTF-8"?><Result><Status>OK</Status></Result>'
LIST_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Result><Status>OK</Status><Search><TotalCount>2</TotalCount>
<OrderInfo><Index>1</Index><ShipInvoiceNumber1>123456789012</ShipInvoiceNumber1><ShipInvoiceNumber2></ShipInvoiceNumber2>
<OrderId>pandora-10031001</OrderId><OrderTime>2026-12-14T20:49:10+09:00</OrderTime><ShipCompanyCode>1002</ShipCompanyCode>
<ShipDate>2026-12-15</ShipDate><StoreStatus>1</StoreStatus></OrderInfo>
<OrderInfo><Index>2</Index><OrderId>pandora-10031002</OrderId><OrderTime>2026-12-11T19:37:16+09:00</OrderTime>
<StoreStatus>1</StoreStatus></OrderInfo>
</Search></Result>""".encode()


class FakeSend:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body):
        self.calls.append({"url": url, "headers": headers, "body": body.decode("utf-8") if body else ""})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def yahoo(responses, config=None, path=None):
    send = FakeSend(responses)
    clock = Clock()
    return y.Yahoo(dict(config or CONFIG), path, send=send, sleep=clock.sleep, clock=clock.clock), send, clock


class TokenTest(unittest.TestCase):
    def test_refresh_uses_basic_and_bearer(self):
        api, send, _ = yahoo([TOKEN_OK, (200, OK_XML)])
        api.ship_status_processing("pandora-1")
        token_call, api_call = send.calls
        self.assertEqual(token_call["url"], y.TOKEN_URL)
        self.assertTrue(token_call["headers"]["Authorization"].startswith("Basic "))
        self.assertEqual(urllib.parse.parse_qs(token_call["body"]), {"grant_type": ["refresh_token"], "refresh_token": ["RT_old"]})
        self.assertEqual(api_call["headers"]["Authorization"], "Bearer AT_123")

    def test_refresh_failure_stops_with_hint_and_hides_secrets(self):
        api, _, _ = yahoo([(400, json.dumps({"error": "invalid_grant", "error_description": "bad RT_old CSEC_def"}).encode())])
        with self.assertRaises(y.YahooStop) as cm:
            api.refresh()
        msg = str(cm.exception)
        self.assertIn("認可し直し", msg)
        self.assertNotIn("RT_old", msg)
        self.assertNotIn("CSEC_def", msg)

    def test_new_refresh_token_written_back(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "yahoo_order.json"
            path.write_text(json.dumps(CONFIG), encoding="utf-8")
            config, _ = y.load_config(path)
            api, _, _ = yahoo([(200, json.dumps({"access_token": "AT", "refresh_token": "RT_new"}).encode())], config, path)
            api.refresh()
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["refresh_token"], "RT_new")
            self.assertEqual(saved["client_secret"], "CSEC_def")
            self.assertEqual(list(Path(d).iterdir()), [path])

    def test_same_refresh_token_not_written(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "yahoo_order.json"
            path.write_text(json.dumps(CONFIG), encoding="utf-8")
            before = path.stat().st_mtime_ns
            api, _, _ = yahoo([TOKEN_OK], CONFIG, path)
            api.refresh()
            self.assertEqual(path.stat().st_mtime_ns, before)

    def test_missing_keys(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "yahoo_order.json"
            path.write_text(json.dumps({"client_id": "x"}), encoding="utf-8")
            with self.assertRaises(SystemExit):
                y.load_config(path)


class CallTest(unittest.TestCase):
    def test_503_retried_once(self):
        api, send, clock = yahoo([TOKEN_OK, (503, b""), (200, OK_XML)])
        api.ship_status_processing("pandora-1")
        self.assertEqual(len(send.calls), 3)
        self.assertIn(10.0, clock.sleeps)

    def test_network_error_twice_stops(self):
        api, _, _ = yahoo([TOKEN_OK, urllib.error.URLError("x"), urllib.error.URLError("x")])
        with self.assertRaises(y.YahooStop):
            api.ship_status_processing("pandora-1")

    def test_401_stops(self):
        api, _, _ = yahoo([TOKEN_OK, (401, b"<Error><Message>token expired AT_123</Message><Code>px-04102</Code></Error>")])
        with self.assertRaises(y.YahooStop) as cm:
            api.change_order("pandora-1", ship_date=date(2026, 12, 15))
        self.assertNotIn("AT_123", str(cm.exception))

    def test_error_xml_is_order_error(self):
        api, _, _ = yahoo([TOKEN_OK, (400, b"<Error><Message>bad invoice</Message><Code>od-1</Code></Error>")])
        with self.assertRaises(y.YahooOrderError) as cm:
            api.change_order("pandora-1", ship_company="1001", invoices=("x",))
        self.assertIn("od-1", str(cm.exception))

    def test_status_ng_is_order_error(self):
        api, _, _ = yahoo([TOKEN_OK, (200, b"<Result><Status>NG</Status></Result>")])
        with self.assertRaises(y.YahooOrderError):
            api.ship_status_processing("pandora-1")

    def test_list_error_stops(self):
        api, _, _ = yahoo([TOKEN_OK, (400, b"<Error><Message>bad</Message><Code>x</Code></Error>")])
        with self.assertRaises(y.YahooStop):
            api.list_orders(1, datetime(2026, 11, 15), datetime(2026, 12, 15))


class XmlTest(unittest.TestCase):
    def test_list_xml(self):
        root = ET.fromstring(y.build_list_xml("pandora", 1, datetime(2026, 11, 15, 0, 0), datetime(2026, 12, 15, 9, 30)))
        self.assertEqual(root.findtext("Search/Result"), "2000")
        self.assertEqual(root.findtext("Search/Condition/OrderTimeFrom"), "20261115000000")
        self.assertEqual(root.findtext("Search/Condition/OrderTimeTo"), "20261215093000")
        self.assertEqual(root.findtext("Search/Condition/StoreStatus"), "1")
        self.assertIn("ShipInvoiceNumber2", root.findtext("Search/Field"))
        self.assertEqual(root.findtext("SellerId"), "pandora")

    def test_change_xml_info(self):
        root = ET.fromstring(y.build_change_xml("pandora", "pandora-1", ship_date=date(2026, 12, 15), store_status=5))
        self.assertEqual(root.findtext("Target/OrderId"), "pandora-1")
        self.assertEqual(root.findtext("Order/StoreStatus"), "5")
        self.assertEqual(root.findtext("Order/Ship/ShipDate"), "20261215")
        self.assertIsNone(root.find("Order/Ship/ShipCompanyCode"))

    def test_change_xml_invoices(self):
        root = ET.fromstring(y.build_change_xml("pandora", "pandora-1", ship_company="1001", invoices=("a1", "b2")))
        self.assertIsNone(root.find("Order/StoreStatus"))
        self.assertEqual(root.findtext("Order/Ship/ShipCompanyCode"), "1001")
        self.assertEqual(root.findtext("Order/Ship/ShipInvoiceNumber1"), "a1")
        self.assertEqual(root.findtext("Order/Ship/ShipInvoiceNumber2"), "b2")
        with self.assertRaises(ValueError):
            y.build_change_xml("pandora", "x", invoices=("1", "2", "3"))

    def test_ship_status_xml(self):
        root = ET.fromstring(y.build_ship_status_xml("pandora", "pandora-1"))
        self.assertEqual(root.findtext("Target/IsPointFix"), "true")
        self.assertEqual(root.findtext("Order/Ship/ShipStatus"), "2")

    def test_parse_list(self):
        orders = y.parse_list(ET.fromstring(LIST_XML))
        self.assertEqual(len(orders), 2)
        a, b = orders
        self.assertEqual(a.order_id, "pandora-10031001")
        self.assertEqual(a.order_time, datetime(2026, 12, 14, 20, 49, 10))
        self.assertEqual(a.ship_date, date(2026, 12, 15))
        self.assertEqual(a.ship_company, "1002")
        self.assertEqual(a.invoices, ("123456789012",))
        self.assertEqual(b.ship_date, None)
        self.assertEqual(b.invoices, ())

    def test_list_orders_end_to_end(self):
        api, send, _ = yahoo([TOKEN_OK, (200, LIST_XML)])
        orders = api.list_orders(1, datetime(2026, 11, 15), datetime(2026, 12, 15))
        self.assertEqual([o.order_id for o in orders], ["pandora-10031001", "pandora-10031002"])
        self.assertTrue(send.calls[1]["url"].endswith("/orderList"))


if __name__ == "__main__":
    unittest.main()
