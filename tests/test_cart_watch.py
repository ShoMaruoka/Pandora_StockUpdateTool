"""カート喪失・利益判定の深夜の入口（Task C5）。Amazon・Chatwork には接続しない。"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import cart_fetch as cf  # noqa: E402
import cart_store as cs  # noqa: E402
from alert_files import JST  # noqa: E402
from cart_watch import main  # noqa: E402

D = Decimal
ME = "MYSELLER"
NOW = datetime(2026, 12, 11, 2, 0, tzinfo=JST)
HEADER = "商品名\t出品者SKU\t価格\t数量\t商品IDタイプ\t商品ID\tフルフィルメント・チャンネル\tmerchant-shipping-group\tポイント\tステータス"


def report() -> bytes:
    rows = [
        "A\t100\t5000\t3\t1\tB0000000A1\tDEFAULT\t倉庫（メール便）\t0\tActive",
        "A2\t100x2\t9800\t1\t1\tB0000000A1\tDEFAULT\t倉庫（宅配便）\t0\tActive",
        "B\t200\t3000\t5\t4\t4900000000002\tDEFAULT\t倉庫（宅配便）\t30\tActive",
        "C\t300\t1000\t0\t1\tB0000000C3\tDEFAULT\t倉庫（宅配便）\t0\tInactive",
        "D\t400\t2000\t2\t1\tB0000000D4\tDEFAULT\t倉庫（宅配便）\t0\tActive",
    ]
    return ("\n".join([HEADER, *rows]) + "\n").encode("utf-8")


def offer(seller, price):
    return {"sellerId": seller, "fulfillmentType": "AFN", "listingPrice": {"amount": price},
            "shippingOptions": [{"price": {"amount": 0}, "shippingOptionType": "DEFAULT"}],
            "points": {"pointsMonetaryValue": {"amount": 0}},
            "featuredOfferSegments": [{"segmentDetails": {"glanceViewWeightPercentage": 100}}]}


class FakeSources:
    def __init__(self, *, listings=None, summary_error=None, fee_error=None):
        self.raw = report() if listings is None else listings
        self.summary_error, self.fee_error = summary_error, fee_error
        self.calls: list[tuple] = []
        self.messages: list[str] = []

    def listings(self) -> bytes:
        if isinstance(self.raw, Exception):
            raise SystemExit(str(self.raw))
        return self.raw

    def caller(self):
        def call(method, path, body=None):
            self.calls.append((method, path, body))
            if path.startswith(cf.PRICING_PATH):
                skus = parse_qs(urlsplit(path).query)["Skus"][0].split(",")
                asin = {"100": "B0000000A1", "100x2": "B0000000A1", "200": "B0000000B2", "400": "B0000000D4"}
                return {"payload": [{"status": "Success", "SellerSKU": s, "Product": {
                    "Identifiers": {"MarketplaceASIN": {"ASIN": asin[s]}},
                    "Offers": [{"BuyingPrice": {"ListingPrice": {"Amount": 1}, "Shipping": {"Amount": 0},
                                                "Points": {"PointsMonetaryValue": {"Amount": 0}}}}]}} for s in skus]}
            if path == cf.SUMMARY_PATH:
                if self.summary_error:
                    raise SystemExit(self.summary_error)
                won = {"B0000000D4"}
                return {"responses": [{"status": {"statusCode": 200}, "body": {"asin": r["asin"], "featuredBuyingOptions": [
                    {"buyingOptionType": "New", "segmentedFeaturedOffers": [offer(ME if r["asin"] in won else "OTHER", 4500)]}]}}
                    for r in body["requests"]]}
            if path == cf.FEES_PATH:
                if self.fee_error:
                    raise SystemExit(self.fee_error)
                return [{"Status": "Success", "FeesEstimateIdentifier": {"IdValue": r["IdValue"]},
                         "FeesEstimate": {"TotalFeesEstimate": {"Amount": 468}}} for r in body]
            raise AssertionError(path)

        return call, ME

    def notify(self, message: str) -> str:
        self.messages.append(message)
        return "送りました"


class Watch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "wholesale_alert.db"

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, argv, sources):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--db", str(self.db), *argv], sources=sources, now=NOW, sleep=lambda s: None)
        return code, out.getvalue(), err.getvalue()

    def test_saves_observation(self):
        sources = FakeSources()
        code, out, _ = self.run_main([], sources)
        self.assertEqual(code, 0)
        watch = cs.load_watch(self.db, "2026-12-11")
        self.assertEqual({r["sku"] for r in watch["listings"]}, {"100", "100x2", "200", "400"})  # 出品中だけ
        jan = next(r for r in watch["listings"] if r["sku"] == "200")
        self.assertEqual(jan["asin"], "B0000000B2")
        self.assertEqual(watch["states"]["B0000000A1"]["state"], "LOST")
        self.assertEqual(watch["states"]["B0000000D4"]["state"], "WON")
        # 手数料は LOST の SKU だけ、カート価格で
        self.assertEqual(set(watch["fees"]), {"100", "100x2", "200"})
        self.assertEqual(watch["fees"]["100"], {"price": D(4500), "fee": D(468)})
        self.assertEqual(watch["run"]["status"], "成功")
        self.assertIn("WON 1", out)
        self.assertEqual(sources.messages, [])  # 成功は通知しない（朝の卸在庫チェックで知らせる）

    def test_asin_requested_once(self):
        sources = FakeSources()
        self.run_main([], sources)
        asins = [r["asin"] for m, p, b in sources.calls if p == cf.SUMMARY_PATH for r in b["requests"]]
        self.assertEqual(sorted(asins), ["B0000000A1", "B0000000B2", "B0000000D4"])

    def test_dry_run_does_not_save(self):
        code, out, _ = self.run_main(["--dry-run"], FakeSources())
        self.assertEqual(code, 0)
        self.assertFalse(self.db.exists())
        self.assertIn("保存していません", out)

    def test_limit(self):
        sources = FakeSources()
        self.run_main(["--limit", "1"], sources)
        asins = [r["asin"] for m, p, b in sources.calls if p == cf.SUMMARY_PATH for r in b["requests"]]
        self.assertEqual(len(asins), 1)

    def test_report_failure_is_recorded_and_notified(self):
        sources = FakeSources(listings=RuntimeError("出品レポートを取れませんでした: FATAL"))
        code, _, err = self.run_main([], sources)
        self.assertEqual(code, 1)
        self.assertIsNone(cs.load_watch(self.db, "2026-12-11"))
        self.assertEqual(cs.last_run(self.db)["status"], "失敗")
        self.assertEqual(len(sources.messages), 1)
        self.assertIn("カート", sources.messages[0])
        self.assertIn("FATAL", err)

    def test_cart_failure_is_partial(self):
        sources = FakeSources(summary_error="Amazon がエラーを返しました (403)")
        code, _, _ = self.run_main([], sources)
        self.assertEqual(code, 1)
        watch = cs.load_watch(self.db, "2026-12-11")
        self.assertEqual(watch["run"]["status"], "一部失敗")
        self.assertTrue(all(s["state"] == "UNKNOWN" for s in watch["states"].values()))
        self.assertEqual(watch["fees"], {})
        self.assertEqual(len(sources.messages), 1)
        self.assertIn("一部", sources.messages[0])

    def test_fee_failure_is_partial(self):  # 全件試験で手数料 0/1706 だった
        sources = FakeSources(fee_error="Amazon がエラーを返しました (403): Unauthorized")
        code, _, _ = self.run_main([], sources)
        self.assertEqual(code, 1)
        watch = cs.load_watch(self.db, "2026-12-11")
        self.assertEqual(watch["run"]["status"], "一部失敗")
        self.assertEqual(len(sources.messages), 1)
        self.assertIn("手数料を取れなかった塊 1", sources.messages[0])

    def test_empty_report_is_failure(self):
        sources = FakeSources(listings=(HEADER + "\n").encode("utf-8"))
        code, _, _ = self.run_main([], sources)
        self.assertEqual(code, 1)
        self.assertEqual(cs.last_run(self.db)["status"], "失敗")


if __name__ == "__main__":
    unittest.main()
