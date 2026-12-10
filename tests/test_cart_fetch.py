"""カート喪失・利益判定の Amazon からの取得（Task C4）。Amazon には接続しない。"""
from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import cart_fetch as cf  # noqa: E402

D = Decimal
ME = "MYSELLER"
HEADER = "商品名\t出品ID\t出品者SKU\t価格\t数量\t出品日\t商品IDタイプ\tコンディション説明\tコンディション\t国外へ配送可\t迅速な配送\t商品ID\t在庫数\tフルフィルメント・チャンネル\tmerchant-shipping-group\tポイント\tステータス"


def report(*rows: str) -> bytes:
    return ("\n".join([HEADER, *rows]) + "\n").encode("utf-8")


def row(sku, price="1000", qty="5", id_type="1", pid="B000000001", group="倉庫（メール便）", points="0", status="Active", channel="DEFAULT"):
    return "\t".join(["名前", "L1", sku, price, qty, "2020-01-01", id_type, "", "11", "", "", pid, "0", channel, group, points, status])


class Listings(unittest.TestCase):
    def test_parse(self):
        rows = cf.parse_listings(report(
            row("100", price="4637", qty="4", pid="B0D72HRHD8", points="46"),
            row("200", id_type="4", pid="4514133070008", group="移行された配送パターン（倉庫-宅配便）"),
            row("300", group="不明なパターン", status="Inactive"),
        ))
        first = rows[0]
        self.assertEqual(first["sku"], "100")
        self.assertEqual(first["asin"], "B0D72HRHD8")
        self.assertEqual(first["price"], D(4637))
        self.assertEqual(first["quantity"], 4)
        self.assertEqual(first["points"], D(46))
        self.assertEqual(first["shipping_kind"], "メール便")
        self.assertTrue(first["active"])
        self.assertEqual(rows[1]["asin"], "")  # JAN で出品。ASIN は getPricing で引く
        self.assertEqual(rows[1]["jan"], "4514133070008")
        self.assertEqual(rows[1]["shipping_kind"], "宅配便")
        self.assertIsNone(rows[2]["shipping_kind"])
        self.assertFalse(rows[2]["active"])

    def test_blank_numbers_are_unknown(self):
        rows = cf.parse_listings(report(row("100", price="", qty="", points="")))
        self.assertIsNone(rows[0]["price"])
        self.assertIsNone(rows[0]["quantity"])
        self.assertIsNone(rows[0]["points"])

    def test_cp932(self):
        raw = report(row("100")).decode("utf-8").encode("cp932")
        self.assertEqual(cf.parse_listings(raw)[0]["sku"], "100")

    def test_fba_is_not_active(self):
        rows = cf.parse_listings(report(row("100", channel="AMAZON_JP")))
        self.assertFalse(rows[0]["active"])

    def test_missing_sku_column(self):
        with self.assertRaises(ValueError):
            cf.parse_listings("a\tb\n1\t2\n".encode("utf-8"))


class FakeAmazon:
    """パスごとに応答を返す。例外を返すと SystemExit にする（既存のやり直し後のエラーと同じ）。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str, object]] = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        result = self.handler(method, path, body)
        if isinstance(result, Exception):
            raise SystemExit(str(result))
        return result


def summary_item(asin, seller=None, status=200):
    body = {"asin": asin, "featuredBuyingOptions": []}
    if seller:
        body["featuredBuyingOptions"] = [{"buyingOptionType": "New", "segmentedFeaturedOffers": [{
            "sellerId": seller, "fulfillmentType": "MFN",
            "listingPrice": {"amount": 900, "currencyCode": "JPY"},
            "shippingOptions": [{"price": {"amount": 0}, "shippingOptionType": "DEFAULT"}],
            "points": {"pointsMonetaryValue": {"amount": 9}},
            "featuredOfferSegments": [{"segmentDetails": {"glanceViewWeightPercentage": 100}}]}]}]
    return {"status": {"statusCode": status}, "body": body}


class Summaries(unittest.TestCase):
    def test_batches_and_wait(self):
        asins = [f"B{n:09d}" for n in range(45)]

        def handler(method, path, body):
            return {"responses": [summary_item(r["asin"], "OTHER") for r in body["requests"]]}

        fake, waits = FakeAmazon(handler), []
        result = cf.fetch_summaries(asins, fake, ME, sleep=waits.append)
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual([len(c[2]["requests"]) for c in fake.calls], [20, 20, 5])
        self.assertEqual(waits, [cf.SUMMARY_INTERVAL, cf.SUMMARY_INTERVAL])
        self.assertEqual(fake.calls[0][1], cf.SUMMARY_PATH)
        request = fake.calls[0][2]["requests"][0]
        self.assertEqual(request["uri"], cf.SUMMARY_URI)
        self.assertIn("featuredBuyingOptions", request["includedData"])
        self.assertEqual(len(result["states"]), 45)
        self.assertTrue(all(s["state"] == "LOST" for s in result["states"].values()))
        self.assertEqual(result["failed_batches"], 0)

    def test_failed_batch_is_unknown_and_continues(self):
        asins = [f"B{n:09d}" for n in range(60)]

        def handler(method, path, body):
            if body["requests"][0]["asin"] == "B000000020":
                return RuntimeError("Amazon がエラーを返しました (500)")
            return {"responses": [summary_item(r["asin"], ME) for r in body["requests"]]}

        result = cf.fetch_summaries(asins, FakeAmazon(handler), ME, sleep=lambda s: None)
        states = result["states"]
        self.assertEqual(states["B000000000"]["state"], "WON")
        self.assertEqual(states["B000000020"]["state"], "UNKNOWN")
        self.assertIn("500", states["B000000020"]["error"])
        self.assertEqual(states["B000000040"]["state"], "WON")
        self.assertEqual(result["failed_batches"], 1)

    def test_stops_after_repeated_failures(self):
        asins = [f"B{n:09d}" for n in range(100)]
        fake = FakeAmazon(lambda m, p, b: RuntimeError("Amazon がエラーを返しました (403)"))
        result = cf.fetch_summaries(asins, fake, ME, sleep=lambda s: None)
        self.assertEqual(len(fake.calls), cf.MAX_FAILED_BATCHES)
        self.assertEqual(len(result["states"]), 100)
        self.assertTrue(all(s["state"] == "UNKNOWN" for s in result["states"].values()))
        self.assertTrue(result["aborted"])

    def test_missing_response_is_unknown(self):
        fake = FakeAmazon(lambda m, p, b: {"responses": [summary_item("B000000000", ME)]})
        result = cf.fetch_summaries(["B000000000", "B000000001"], fake, ME, sleep=lambda s: None)
        self.assertEqual(result["states"]["B000000001"]["state"], "UNKNOWN")

    def test_response_matched_by_asin_not_order(self):
        fake = FakeAmazon(lambda m, p, b: {"responses": [summary_item("B2", "OTHER"), summary_item("B1", ME)]})
        result = cf.fetch_summaries(["B1", "B2"], fake, ME, sleep=lambda s: None)
        self.assertEqual(result["states"]["B1"]["state"], "WON")
        self.assertEqual(result["states"]["B2"]["state"], "LOST")


def pricing_item(sku, asin="B0X", price=1000.0, shipping=0.0, points=10):
    return {"status": "Success", "SellerSKU": sku, "Product": {
        "Identifiers": {"MarketplaceASIN": {"ASIN": asin}},
        "Offers": [{"BuyingPrice": {"ListingPrice": {"Amount": price}, "Shipping": {"Amount": shipping},
                                    "Points": {"PointsNumber": points, "PointsMonetaryValue": {"Amount": points}}}}]}}


class Pricing(unittest.TestCase):
    def test_batches_and_parse(self):
        skus = [str(n) for n in range(25)]

        def handler(method, path, body):
            query = parse_qs(urlsplit(path).query)
            return {"payload": [pricing_item(s, asin="A" + s) for s in query["Skus"][0].split(",")]}

        fake, waits = FakeAmazon(handler), []
        result = cf.fetch_pricing(skus, fake, sleep=waits.append)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.calls[0][0], "GET")
        self.assertEqual(waits, [cf.PRICING_INTERVAL])
        self.assertEqual(result["7"], {"asin": "A7", "price": D(1000), "shipping": D(0), "points": D(10)})

    def test_error_items_are_left_out(self):
        fake = FakeAmazon(lambda m, p, b: {"payload": [{"status": "ClientError", "SellerSKU": "1"}, pricing_item("2")]})
        result = cf.fetch_pricing(["1", "2"], fake, sleep=lambda s: None)
        self.assertNotIn("1", result)
        self.assertIn("2", result)

    def test_failed_call_is_left_out(self):
        fake = FakeAmazon(lambda m, p, b: RuntimeError("500"))
        self.assertEqual(cf.fetch_pricing(["1"], fake, sleep=lambda s: None), {})


def fee_item(sku, total=482.0, status="Success"):
    item = {"Status": status, "FeesEstimateIdentifier": {"IdValue": sku, "SellerInputIdentifier": sku}}
    if status == "Success":
        item["FeesEstimate"] = {"TotalFeesEstimate": {"CurrencyCode": "JPY", "Amount": total}}
    return item


class Fees(unittest.TestCase):
    def test_request_and_parse(self):
        def handler(method, path, body):
            return [fee_item(r["IdValue"]) for r in body]

        fake = FakeAmazon(handler)
        result = cf.fetch_fees([("100", D(4637)), ("200", D("1595"))], fake, sleep=lambda s: None)
        method, path, body = fake.calls[0]
        self.assertEqual((method, path), ("POST", cf.FEES_PATH))
        request = body[0]
        self.assertEqual(request["IdType"], "SellerSKU")
        self.assertFalse(request["FeesEstimateRequest"]["IsAmazonFulfilled"])
        self.assertEqual(request["FeesEstimateRequest"]["PriceToEstimateFees"]["ListingPrice"]["Amount"], 4637)
        self.assertEqual(result["100"], {"price": D(4637), "fee": D(482)})

    def test_errors_are_unknown(self):
        fake = FakeAmazon(lambda m, p, b: [fee_item("100", status="ClientError")])
        result = cf.fetch_fees([("100", D(1000)), ("200", D(1000))], fake, sleep=lambda s: None)
        self.assertEqual(result, {})

    def test_batches(self):
        fake = FakeAmazon(lambda m, p, b: [fee_item(r["IdValue"]) for r in b])
        waits = []
        cf.fetch_fees([(str(n), D(1000)) for n in range(25)], fake, sleep=waits.append)
        self.assertEqual([len(c[2]) for c in fake.calls], [20, 5])
        self.assertEqual(waits, [cf.FEES_INTERVAL])


class FeeFailures(unittest.TestCase):
    def test_failed_batches_are_counted(self):  # 全件試験で手数料が 0/1706 でも「成功」に見えた
        def handler(method, path, body):
            raise SystemExit("Amazon がエラーを返しました (403): Unauthorized")

        failures = []
        result = cf.fetch_fees([("100", D(1000))], FakeAmazon(handler), sleep=lambda s: None, failures=failures)
        self.assertEqual(result, {})
        self.assertEqual(len(failures), 1)
        self.assertIn("403", failures[0])


class TokenRefresh(unittest.TestCase):
    """アクセストークンは 1 時間で切れる。全件の取得は約 70 分かかる（全件試験で後半がすべて失敗した）。"""

    def setUp(self):
        import amazon_listings as al

        self.al = al
        self.saved = (al._access_token, al._sp_json, al._sp_get)
        self.tokens, self.now = [], [0.0]
        self.store = {"access_token": "T0", "token_at": 0.0}

        def fake_token(store):
            self.tokens.append(self.now[0])
            store["access_token"] = f"T{len(self.tokens)}"

        self.answers = []

        def fake_json(store, method, path, body):
            answer = self.answers.pop(0) if self.answers else {"ok": store["access_token"]}
            if isinstance(answer, BaseException):
                raise answer
            return answer

        al._access_token, al._sp_json, al._sp_get = fake_token, fake_json, lambda store, path: fake_json(store, "GET", path, None)

    def tearDown(self):
        self.al._access_token, self.al._sp_json, self.al._sp_get = self.saved

    def call(self):
        return cf.make_caller(self.store, clock=lambda: self.now[0])

    def test_refreshes_before_an_hour(self):
        call = self.call()
        self.now[0] = 44 * 60
        self.assertEqual(call("POST", "/x", {}), {"ok": "T0"})
        self.now[0] = cf.TOKEN_REFRESH_SECONDS
        self.assertEqual(call("POST", "/x", {}), {"ok": "T1"})
        self.assertEqual(self.tokens, [cf.TOKEN_REFRESH_SECONDS])
        self.assertEqual(self.store["token_at"], cf.TOKEN_REFRESH_SECONDS)

    def test_retries_once_after_403(self):
        call = self.call()
        self.answers = [SystemExit("Amazon がエラーを返しました (403): expired")]
        self.assertEqual(call("GET", "/x"), {"ok": "T1"})
        self.assertEqual(len(self.tokens), 1)
        self.answers = [SystemExit("Amazon がエラーを返しました (403): x"), SystemExit("Amazon がエラーを返しました (403): x")]
        with self.assertRaises(SystemExit):
            call("POST", "/x", {})
        self.assertEqual(len(self.tokens), 2)

    def test_other_errors_do_not_refresh(self):
        call = self.call()
        self.answers = [SystemExit("Amazon がエラーを返しました (400): bad")]
        with self.assertRaises(SystemExit):
            call("POST", "/x", {})
        self.assertEqual(self.tokens, [])


class Secrets(unittest.TestCase):
    def test_error_text_is_redacted(self):
        store = {"client_secret": "SECRET-123", "seller_id": ME}
        self.assertNotIn("SECRET-123", cf.short_error(SystemExit("bad SECRET-123 MYSELLER"), store))


if __name__ == "__main__":
    unittest.main()
