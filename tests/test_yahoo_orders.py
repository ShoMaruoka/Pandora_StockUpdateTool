"""Yahoo の注文 API。外部には接続しない。"""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path
from unittest import mock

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
<ShipDate>2026-12-15</ShipDate><StoreStatus>1</StoreStatus><ShipStatus>1</ShipStatus></OrderInfo>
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


def rsa_key():
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private, private.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)


EXPIRED = (b"<Error><Message>AccessToken has been expired. This API session is shorter than another API.</Message>"
           b"<Code>px-04102</Code></Error>")


class PublicKeyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "yahoo_order.json"
        self.private, pem = rsa_key()
        (Path(tmp.name) / "yahoo_public.key").write_bytes(pem)
        self.config = {**CONFIG, "public_key_file": "yahoo_public.key", "public_key_version": 2}

    def load(self, config):
        self.path.write_text(json.dumps(config), encoding="utf-8")
        return y.load_config(self.path)

    def api(self, responses):
        config, path = self.load(self.config)
        send = FakeSend(responses)
        return y.Yahoo(config, path, send=send, sleep=lambda s: None, wall=lambda: 1765850000.9), send

    def test_signature_headers(self):
        from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15

        api, send = self.api([TOKEN_OK, (200, LIST_XML, {"X-SWS-Authorize-Status": "authorized"})])
        with mock.patch("builtins.print") as out:
            api.list_orders(1, datetime(2026, 11, 15), datetime(2026, 12, 15))
        token, call = send.calls
        self.assertNotIn("X-sws-signature", token["headers"])
        self.assertEqual(call["headers"]["X-sws-signature-version"], "2")
        plain = self.private.decrypt(base64.b64decode(call["headers"]["X-sws-signature"]), PKCS1v15())
        self.assertEqual(plain, b"pandora:1765850000")
        out.assert_called_once_with("Yahoo 公開鍵認証: authorized")

    def test_failed_key_is_shown_though_200(self):
        api, _ = self.api([TOKEN_OK, (200, OK_XML, {"x-sws-authorize-status": "expired-key-version"})])
        with mock.patch("builtins.print") as out:
            api.change_order("pandora-1", ship_date=date(2026, 12, 15))
        self.assertIn("expired-key-version（失敗", out.call_args[0][0])

    def test_expired_session_tells_what_to_do(self):
        api, _ = self.api([TOKEN_OK, (401, EXPIRED, {"X-SWS-Authorize-Status": "unauthorized"})])
        with mock.patch("builtins.print"), self.assertRaises(y.YahooStop) as cm:
            api.list_orders(1, datetime(2026, 11, 15), datetime(2026, 12, 15))
        self.assertIn("認可し直し", str(cm.exception))
        self.assertIn("unauthorized", str(cm.exception))

    def test_without_key_no_header(self):
        api, send, _ = yahoo([TOKEN_OK, (401, EXPIRED)])
        with self.assertRaises(y.YahooStop) as cm:
            api.list_orders(1, datetime(2026, 11, 15), datetime(2026, 12, 15))
        self.assertIn("12 時間", str(cm.exception))
        self.assertNotIn("X-sws-signature", send.calls[1]["headers"])

    def test_bad_settings_stop_at_load(self):
        (self.path.parent / "bad.key").write_text("abc", encoding="utf-8")
        for change in ({"public_key_version": ""}, {"public_key_file": ""}, {"public_key_file": "none.key"},
                       {"public_key_file": "bad.key"}):
            with self.subTest(change), self.assertRaises(SystemExit):
                self.load({**self.config, **change})

    def test_refresh_write_back_keeps_key_settings(self):
        api, _ = self.api([(200, json.dumps({"access_token": "AT", "refresh_token": "RT_new"}).encode())])
        api.refresh()
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual((saved["public_key_file"], saved["public_key_version"]), ("yahoo_public.key", 2))


class ReauthorizeTest(unittest.TestCase):
    NEW = (200, json.dumps({"access_token": "AT_new", "refresh_token": "RT_new"}).encode())

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "yahoo_order.json"
        self.path.write_text(json.dumps({**CONFIG, "memo": "残す"}), encoding="utf-8")
        self.opened = []

    def run_auth(self, responses, answer):
        send = FakeSend(responses)
        state = lambda: urllib.parse.parse_qs(urllib.parse.urlsplit(self.opened[0]).query)["state"][0]
        with mock.patch("builtins.print") as out:
            try:
                y.reauthorize(self.path, ask=lambda _: answer(state()), browse=self.opened.append,
                              make=lambda c, p: y.Yahoo(c, p, send=send, sleep=lambda s: None))
            finally:
                self.out = "\n".join(str(c[0][0]) for c in out.call_args_list)
        return send

    def saved(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_url_pasted_verified_then_saved(self):
        send = self.run_auth([self.NEW, (200, LIST_XML)], lambda s: f" https://www.yahoo.co.jp/?code=abCD1234&state={s} ")
        self.assertEqual(urllib.parse.parse_qs(send.calls[0]["body"]),
                         {"grant_type": ["authorization_code"], "code": ["abCD1234"], "redirect_uri": [y.REDIRECT_URI]})
        self.assertEqual(send.calls[1]["headers"]["Authorization"], "Bearer AT_new")
        self.assertEqual(self.saved(), {**CONFIG, "memo": "残す", "refresh_token": "RT_new",
                                        "authorized_at": self.saved()["authorized_at"]})
        self.assertIn("12 時間で切れます", self.out)
        for secret in ("RT_new", "AT_new", "CSEC_def", "abCD1234"):
            self.assertNotIn(secret, self.out)

    def test_code_only(self):
        self.run_auth([self.NEW, (200, LIST_XML)], lambda s: "abCD1234")
        self.assertEqual(self.saved()["refresh_token"], "RT_new")

    def test_next_date_shown_when_key_works(self):
        _, pem = rsa_key()
        (self.path.parent / "k.key").write_bytes(pem)
        self.path.write_text(json.dumps({**CONFIG, "public_key_file": "k.key", "public_key_version": "1"}), encoding="utf-8")
        self.run_auth([self.NEW, (200, LIST_XML, {"X-SWS-Authorize-Status": "authorized"})], lambda s: "abCD1234")
        self.assertIn("までに認可し直してください", self.out)
        self.assertEqual(y.auth_warning(self.saved(), "authorized", datetime.now()), "")

    def test_failures_keep_old_token(self):
        bad = (400, json.dumps({"error": "invalid_grant", "error_description": "abCD1234"}).encode())
        cases = [
            ([], lambda s: "https://www.yahoo.co.jp/?code=abCD1234&state=old"),
            ([], lambda s: "https://www.yahoo.co.jp/?state=" + s),
            ([], lambda s: ""),
            ([bad], lambda s: "abCD1234"),
            ([self.NEW, (401, EXPIRED)], lambda s: "abCD1234"),
            ([self.NEW, (400, b"<Error><Code>x</Code><Message>no store</Message></Error>")], lambda s: "abCD1234"),
        ]
        for i, (responses, answer) in enumerate(cases):
            self.opened.clear()
            with self.subTest(i), self.assertRaises(y.YahooStop) as cm:
                self.run_auth(responses, answer)
            self.assertNotIn("abCD1234", str(cm.exception))
            self.assertEqual(self.saved()["refresh_token"], "RT_old")


class AuthWarningTest(unittest.TestCase):
    KEYED = {**CONFIG, "public_key_file": "k.key", "public_key_version": "2", "authorized_at": "2026-12-16 09:30:00"}

    def test_from_seven_days_before(self):
        self.assertEqual(y.auth_warning(self.KEYED, "authorized", datetime(2027, 1, 5, 18)), "")
        self.assertIn("残り 7 日です（2027-01-13 09:30）", y.auth_warning(self.KEYED, "authorized", datetime(2027, 1, 6, 9)))
        self.assertIn("残り 0 日", y.auth_warning(self.KEYED, "authorized", datetime(2027, 1, 13, 9)))

    def test_key_failure_and_missing_date(self):
        now = datetime(2026, 12, 17, 9)
        self.assertIn("expired-key-version", y.auth_warning(self.KEYED, "expired-key-version", now))
        self.assertIn("記録が無い", y.auth_warning({**self.KEYED, "authorized_at": ""}, "authorized", now))
        self.assertEqual(y.auth_warning(CONFIG, "", now), "")

    def test_token_write_back_does_not_extend(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "yahoo_order.json"
            y.save_refresh_token(path, dict(self.KEYED), "RT_new")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["authorized_at"], "2026-12-16 09:30:00")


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
        self.assertEqual((a.ship_status, b.ship_status), (1, None))
        self.assertEqual(b.ship_date, None)
        self.assertEqual(b.invoices, ())

    def test_list_orders_end_to_end(self):
        api, send, _ = yahoo([TOKEN_OK, (200, LIST_XML)])
        orders = api.list_orders(1, datetime(2026, 11, 15), datetime(2026, 12, 15))
        self.assertEqual([o.order_id for o in orders], ["pandora-10031001", "pandora-10031002"])
        self.assertTrue(send.calls[1]["url"].endswith("/orderList"))


def info_xml(inner, order_id="pandora-1"):
    return (f'<?xml version="1.0" encoding="UTF-8"?><ResultSet><Result><Status>OK</Status><OrderInfo>'
            f"<OrderId>{order_id}</OrderId>{inner}</OrderInfo></Result></ResultSet>").encode()


class NotesTest(unittest.TestCase):
    def test_info_xml_asks_only_id_and_notes(self):
        root = ET.fromstring(y.build_info_xml("pandora", "pandora-1"))
        self.assertEqual(root.findtext("Target/OrderId"), "pandora-1")
        self.assertEqual(root.findtext("Target/Field"), "OrderId,Notes")
        self.assertEqual(root.findtext("SellerId"), "pandora")

    def test_get_notes(self):
        cases = [("<Notes>a\nb</Notes>", "a\nb"), ("<Notes></Notes>", ""), ("<Notes/>", ""), ("", None)]
        for inner, expected in cases:
            api, send, _ = yahoo([TOKEN_OK, (200, info_xml(inner))])
            self.assertEqual(api.get_notes("pandora-1"), expected, inner)
            self.assertTrue(send.calls[1]["url"].endswith("/orderInfo"))

    def test_other_order_is_unreadable(self):
        api, _, _ = yahoo([TOKEN_OK, (200, info_xml("<Notes>x</Notes>", "pandora-2"))])
        self.assertIsNone(api.get_notes("pandora-1"))

    def test_change_xml_notes(self):
        root = ET.fromstring(y.build_change_xml("pandora", "pandora-1", notes="横浜 1234567 <元>\n2 行目"))
        self.assertEqual(root.findtext("Order/Notes"), "横浜 1234567 <元>\n2 行目")
        self.assertIsNone(root.find("Order/Ship"))
        self.assertEqual(root.findtext("SellerId"), "pandora")
        self.assertIsNone(ET.fromstring(y.build_change_xml("pandora", "x", store_status=4)).find("Order/Notes"))

    def test_notes_limit(self):
        self.assertFalse(y.notes_too_long("あ" * 500))
        self.assertTrue(y.notes_too_long("あ" * 500 + "a"))
        with self.assertRaises(ValueError):
            y.build_change_xml("pandora", "x", notes="a" * 1501)


if __name__ == "__main__":
    unittest.main()
