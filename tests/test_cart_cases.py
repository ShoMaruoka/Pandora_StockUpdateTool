"""カート状態と喪失案件（Task C3）。

番号は docs/卸在庫_緊急発注管理ツール_仕様書_v2.0.md 第25章の受入テスト。
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from cart_rules import cart_state, count_cases, group_skus, update_cases  # noqa: E402

ME = "MYSELLER"
DAY1 = datetime(2026, 12, 9, 2, 0)
DAY2 = datetime(2026, 12, 10, 2, 0)
DAY3 = datetime(2026, 12, 11, 2, 0)


def offer(seller, weights, price=5000, shipping=0, points=0, fulfillment="MFN"):
    return {
        "condition": "New",
        "sellerId": seller,
        "fulfillmentType": fulfillment,
        "listingPrice": {"amount": price, "currencyCode": "JPY"},
        "shippingOptions": [{"price": {"amount": shipping, "currencyCode": "JPY"}, "shippingOptionType": "DEFAULT"}],
        "points": {"pointsMonetaryValue": {"amount": points, "currencyCode": "JPY"}, "pointsNumber": points},
        "featuredOfferSegments": [
            {"customerMembership": "DEFAULT", "segmentDetails": {"glanceViewWeightPercentage": w}} for w in weights
        ],
    }


def response(*offers, status=200, option="New"):
    body = {"asin": "B000TEST01", "featuredBuyingOptions": []}
    if offers:
        body["featuredBuyingOptions"] = [{"buyingOptionType": option, "segmentedFeaturedOffers": list(offers)}]
    return {"status": {"statusCode": status}, "body": body}


class State(unittest.TestCase):
    def test_won_alone(self):
        result = cart_state(response(offer(ME, [100])), ME)
        self.assertEqual(result["state"], "WON")
        self.assertEqual(result["other_share"], Decimal(0))

    def test_lost_alone(self):
        result = cart_state(response(offer("OTHER", [60, 40], price=1595, points=16, fulfillment="AFN")), ME)
        self.assertEqual(result["state"], "LOST")
        self.assertEqual(result["featured"]["seller_id"], "OTHER")
        self.assertEqual(result["featured"]["price"], Decimal(1595))
        self.assertEqual(result["featured"]["points"], Decimal(16))
        self.assertEqual(result["featured"]["fulfillment"], "AFN")

    def test_split_other_majority_is_lost(self):
        # 実データ（2026-12-10）: 自社 31.25%、他社 68.75%
        result = cart_state(response(offer(ME, [31.25]), offer("OTHER", [43.75, 6.25, 6.25, 12.5], price=5406)), ME)
        self.assertEqual(result["state"], "LOST")
        self.assertEqual(result["other_share"], Decimal("68.75"))
        self.assertEqual(result["featured"]["price"], Decimal(5406))

    def test_split_other_exactly_half_is_lost(self):
        self.assertEqual(cart_state(response(offer(ME, [50]), offer("OTHER", [50])), ME)["state"], "LOST")

    def test_split_other_minority_is_won(self):
        result = cart_state(response(offer(ME, [60]), offer("OTHER", [40])), ME)
        self.assertEqual(result["state"], "WON")
        self.assertEqual(result["featured"]["seller_id"], ME)

    def test_share_is_normalized(self):
        # 割合の合計が 100 でなくても、返ってきた区分の合計で按分する（30 ÷ 80 = 37.5%）
        result = cart_state(response(offer(ME, [50]), offer("OTHER", [30])), ME)
        self.assertEqual(result["state"], "WON")
        self.assertEqual(result["other_share"], Decimal("37.5"))

    def test_several_others_are_added(self):
        result = cart_state(response(offer(ME, [40]), offer("A", [30]), offer("B", [30], price=4000)), ME)
        self.assertEqual(result["state"], "LOST")
        self.assertEqual(result["featured"]["seller_id"], "A")  # 割合が同じなら先に返ったもの

    def test_c06_explicit_no_featured(self):
        self.assertEqual(cart_state(response(), ME)["state"], "NO_FEATURED")

    def test_used_only_is_no_featured(self):
        self.assertEqual(cart_state(response(offer("OTHER", [100]), option="Used"), ME)["state"], "NO_FEATURED")

    def test_c03_error_is_unknown(self):
        self.assertEqual(cart_state(response(status=400), ME)["state"], "UNKNOWN")
        self.assertEqual(cart_state({"status": {"statusCode": 200}, "body": {"asin": "B"}}, ME)["state"], "UNKNOWN")
        self.assertEqual(cart_state(None, ME)["state"], "UNKNOWN")

    def test_missing_seller_or_share_is_unknown(self):
        self.assertEqual(cart_state(response(offer(None, [100])), ME)["state"], "UNKNOWN")
        self.assertEqual(cart_state(response(offer(ME, [60]), offer("OTHER", [None])), ME)["state"], "UNKNOWN")
        no_segments = offer("OTHER", [])
        self.assertEqual(cart_state(response(no_segments), ME)["state"], "UNKNOWN")


def last(state, at=DAY1):
    return {"state": state, "at": at}


class Cases(unittest.TestCase):
    def test_c01_won_then_lost(self):
        cases, resolved = update_cases({}, {"A": last("WON")}, {"A": "LOST"}, DAY2)
        self.assertEqual(list(cases), ["A"])
        self.assertEqual(cases["A"]["first_seen"], DAY2)
        self.assertEqual(cases["A"]["last_won"], DAY1)
        self.assertEqual(count_cases(cases, DAY2.date()), {"new": 1, "continued": 0, "stale": 0})
        self.assertEqual(resolved, [])

    def test_c02_first_observation_lost(self):
        cases, _ = update_cases({}, {}, {"A": "LOST"}, DAY2)
        self.assertEqual(cases, {})

    def test_lost_after_lost_without_case(self):
        cases, _ = update_cases({}, {"A": last("LOST")}, {"A": "LOST"}, DAY2)
        self.assertEqual(cases, {})

    def test_c03_won_then_unknown(self):
        cases, _ = update_cases({}, {"A": last("WON")}, {"A": "UNKNOWN"}, DAY2)
        self.assertEqual(cases, {})

    def test_not_fetched_counts_as_unknown(self):
        cases, _ = update_cases({}, {"A": last("WON")}, {}, DAY2)
        self.assertEqual(cases, {})

    def test_c04_continue(self):
        cases, _ = update_cases({}, {"A": last("WON")}, {"A": "LOST"}, DAY2)
        cases, _ = update_cases(cases, {"A": last("LOST", DAY2)}, {"A": "LOST"}, DAY3)
        self.assertEqual(cases["A"]["first_seen"], DAY2)
        self.assertEqual(cases["A"]["last_seen"], DAY3)
        self.assertEqual(count_cases(cases, DAY3.date()), {"new": 0, "continued": 1, "stale": 0})

    def test_c05_lost_then_won_resolves(self):
        cases, _ = update_cases({}, {"A": last("WON")}, {"A": "LOST"}, DAY2)
        cases, resolved = update_cases(cases, {"A": last("LOST", DAY2)}, {"A": "WON"}, DAY3)
        self.assertEqual(cases, {})
        self.assertEqual(resolved[0]["asin"], "A")
        self.assertEqual(resolved[0]["resolved_at"], DAY3)

    def test_c06_won_then_no_featured(self):
        cases, _ = update_cases({}, {"A": last("WON")}, {"A": "NO_FEATURED"}, DAY2)
        self.assertEqual(cases["A"]["state"], "NO_FEATURED")

    def test_unknown_keeps_case_as_stale(self):
        cases, _ = update_cases({}, {"A": last("WON")}, {"A": "LOST"}, DAY2)
        cases, resolved = update_cases(cases, {"A": last("LOST", DAY2)}, {"A": "UNKNOWN"}, DAY3)
        self.assertTrue(cases["A"]["stale"])
        self.assertEqual(cases["A"]["last_seen"], DAY2)
        self.assertEqual(resolved, [])
        self.assertEqual(count_cases(cases, DAY3.date()), {"new": 0, "continued": 1, "stale": 1})
        # 次に取れたら stale を外す
        cases, _ = update_cases(cases, {"A": last("LOST", DAY2)}, {"A": "LOST"}, DAY3)
        self.assertFalse(cases["A"]["stale"])

    def test_gap_uses_last_normal(self):
        # 前日が UNKNOWN でも、その前の正常な観測（WON）を見る。呼び出し側が last_normal に入れる
        cases, _ = update_cases({}, {"A": last("WON", DAY1)}, {"A": "LOST"}, DAY3)
        self.assertEqual(cases["A"]["last_won"], DAY1)

    def test_c09_same_day_rerun(self):
        cases, _ = update_cases({}, {"A": last("WON")}, {"A": "LOST"}, DAY2)
        again = DAY2.replace(hour=3)
        cases, _ = update_cases(cases, {"A": last("WON")}, {"A": "LOST"}, again)
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases["A"]["first_seen"], DAY2)
        self.assertEqual(count_cases(cases, DAY2.date()), {"new": 1, "continued": 0, "stale": 0})

    def test_does_not_change_input(self):
        before = {"A": {"asin": "A", "first_seen": DAY1, "last_won": DAY1, "last_seen": DAY1,
                        "state": "LOST", "stale": False, "resolved_at": None}}
        update_cases(before, {}, {"A": "WON"}, DAY2)
        self.assertIsNone(before["A"]["resolved_at"])


class Skus(unittest.TestCase):
    def test_c27_one_case_per_asin(self):
        listings = [
            {"sku": "100", "asin": "A"},
            {"sku": "100x2", "asin": "A"},
            {"sku": "200", "asin": "B"},
            {"sku": "300", "asin": ""},
        ]
        self.assertEqual(group_skus(listings), {"A": ["100", "100x2"], "B": ["200"]})
        cases, _ = update_cases({}, {"A": last("WON")}, {"A": "LOST"}, DAY2)
        self.assertEqual(len(cases), 1)


if __name__ == "__main__":
    unittest.main()
