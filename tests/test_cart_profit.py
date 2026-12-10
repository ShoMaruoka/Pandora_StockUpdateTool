"""カート喪失・利益判定の利益計算（Task C2）。

番号は docs/卸在庫_緊急発注管理ツール_仕様書_v2.0.md 第25章の受入テスト。
C10〜C15・C19 は v2.0 21.6 と同じく、税・手数料・送料を省いて R = P とする（税率 0、費用はすべて仕入に入れる）。
"""
from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from cart_profit import (  # noqa: E402
    Settings,
    divisor,
    match_price,
    min_price,
    passes,
    purchase_amount,
    shipping_cost,
    simulate,
)

D = Decimal


def simple(price, cost, **extra):
    """R = P、費用 C をすべて仕入に入れた入力。"""
    values = {
        "cart_price": D(price),
        "tax_rate": D(0),
        "purchase": None if cost is None else D(cost),
        "shipping": D(0),
        "fee": D(0),
        "points": D(0),
        "amazon_quantity": 5,
        "buyable": True,
        "own_price": D(price) + 100,
    }
    values.update(extra)
    return values


class SimpleCases(unittest.TestCase):
    def check(self, price, cost, rate, required, diff, judge, settings=Settings()):
        result = simulate(simple(price, cost), settings)
        self.assertEqual(result["rate"], D(rate))
        self.assertEqual(result["required"], D(required))
        self.assertEqual(result["diff"], D(diff))
        self.assertEqual(result["judge"], judge)
        return result

    def test_c10(self):
        self.check(19500, 18250, "6.41", 975, 275, "変更可")

    def test_c11(self):
        self.check(24600, 23220, "5.61", 1230, 150, "変更可")

    def test_c12(self):
        self.check(29800, 28950, "2.85", 1490, -640, "見送り")

    def test_c13_rate_ok_but_amount_short(self):
        self.check(3980, 3750, "5.78", 300, -70, "見送り")

    def test_c14(self):
        result = self.check(15500, 15680, "-1.16", 775, -955, "赤字")
        self.assertEqual(result["profit"], D(-180))

    def test_c15_boundary_counts_as_pass(self):
        self.check(6000, 5700, "5.00", 300, 0, "変更可")

    def test_c19_higher_rate(self):
        self.check(19500, 18250, "6.41", 1365, -115, "見送り", Settings(rate=D(7)))


class Unknown(unittest.TestCase):
    def test_c16_missing_cost_is_not_zero(self):
        result = simulate(simple(5200, None), Settings())
        self.assertEqual(result["judge"], "判定不可")
        self.assertIn("原価", result["reasons"])
        self.assertIsNone(result["profit"])

    def test_missing_items_are_all_named(self):
        values = simple(5200, 3000, shipping=None, fee=None, cart_price=None)
        result = simulate(values, Settings())
        self.assertEqual(result["judge"], "判定不可")
        for name in ("カート価格", "送料", "手数料"):
            self.assertIn(name, result["reasons"])

    def test_c20_stale_cart(self):
        result = simulate(simple(19500, 18250, stale=True), Settings())
        self.assertEqual(result["judge"], "判定不可")
        self.assertIn("カート情報が古い", result["reasons"])

    def test_unknown_quantity(self):
        result = simulate(simple(19500, 18250, amazon_quantity=None), Settings())
        self.assertEqual(result["judge"], "判定不可")
        self.assertIn("出品在庫", result["reasons"])


class Restock(unittest.TestCase):
    def test_c08_zero_stock(self):
        result = simulate(simple(19500, 18250, amazon_quantity=0), Settings())
        self.assertEqual(result["judge"], "補充優先")
        self.assertEqual(result["profit"], D(1250))  # 参考表示

    def test_not_buyable(self):
        result = simulate(simple(19500, 18250, buyable=False), Settings())
        self.assertEqual(result["judge"], "補充優先")
        self.assertIn("出品状態確認", result["notes"])

    def test_zero_stock_and_unknown_price_shows_both(self):
        result = simulate(simple(19500, 18250, amazon_quantity=0, cart_price=None), Settings())
        self.assertEqual(result["judge"], "判定不可")
        self.assertIn("補充優先", result["notes"])

    def test_c26_already_cheaper(self):
        result = simulate(simple(19500, 18250, own_price=D(19500)), Settings())
        self.assertEqual(result["judge"], "変更可")
        self.assertIn("価格以外の要因を確認", result["notes"])


class Taxed(unittest.TestCase):
    def test_sales_are_tax_excluded(self):
        values = simple(11000, 6000, tax_rate=D(10), fee=D(1000), shipping=D(500), points=D(110))
        result = simulate(values, Settings())
        # R = 10,000、ポイント 110 → 税抜 100、L = 10,000 − 6,000 − 1,000 − 100 − 500
        self.assertEqual(result["sales"], D(10000))
        self.assertEqual(result["profit"], D(2400))
        self.assertEqual(result["rate"], D("24.00"))

    def test_reduced_rate(self):
        result = simulate(simple(1080, 500, tax_rate=D(8)), Settings())
        self.assertEqual(result["sales"], D(1000))

    def test_amounts_rounded_for_display_only(self):
        # R = 1,000 ÷ 1.1 = 909.09…、L = 909.09… − 600 = 309.09…（m=300 を満たす）
        result = simulate(simple(1000, 600, tax_rate=D(10)), Settings())
        self.assertEqual(result["sales"], D(909))
        self.assertEqual(result["profit"], D(309))
        self.assertEqual(result["judge"], "変更可")


class MinPrice(unittest.TestCase):
    def test_c17_boundary(self):
        fixed, fee_rate = D(16900), D("0.10")
        self.assertEqual(min_price(fixed, fee_rate, D(0), Settings()), 19883)
        self.assertTrue(passes(19883, fixed, fee_rate, D(0), Settings()))
        self.assertFalse(passes(19882, fixed, fee_rate, D(0), Settings()))

    def test_with_tax(self):
        fixed, fee_rate, tax = D(5000), D("0.0945"), D(10)
        price = min_price(fixed, fee_rate, tax, Settings())
        self.assertTrue(passes(price, fixed, fee_rate, tax, Settings()))
        self.assertFalse(passes(price - 1, fixed, fee_rate, tax, Settings()))

    def test_impossible(self):
        self.assertIsNone(min_price(D(100), D("0.95"), D(0), Settings()))

    def test_simulate_gives_min_price(self):
        # 手数料 1,000 円 ÷ 11,000 円 を比例費用率として使う
        values = simple(11000, 6000, tax_rate=D(10), fee=D(1000), shipping=D(500), points=D(110))
        result = simulate(values, Settings())
        self.assertIsNotNone(result["min_price"])
        self.assertLess(result["min_price"], 11000)


class Purchase(unittest.TestCase):
    def test_divisor(self):
        self.assertEqual(divisor(806), D("0.958"))
        self.assertEqual(divisor(1012), D("0.958"))
        self.assertEqual(divisor(1266), D("0.95"))
        self.assertEqual(divisor(None), D("0.95"))

    def test_set_of_six(self):
        # 原価 300 円 × 6 ÷ 0.95
        self.assertEqual(purchase_amount([(D(300), 6, 1)]), D(1800) / D("0.95"))

    def test_divisor_per_component(self):
        parts = [(D(958), 1, 806), (D(950), 2, 1)]
        self.assertEqual(purchase_amount(parts), D(1000) + D(2000))

    def test_missing_component_cost(self):
        self.assertIsNone(purchase_amount([(D(100), 1, 1), (None, 1, 1)]))
        self.assertIsNone(purchase_amount([]))

    def test_shipping(self):
        self.assertEqual(shipping_cost(D(3000), "メール便"), D(200))
        self.assertEqual(shipping_cost(D(3000), "宅配便"), D(500))
        self.assertEqual(shipping_cost(D(10000), "宅配便"), D(0))
        self.assertEqual(shipping_cost(D("9999.99"), "メール便"), D(200))
        self.assertIsNone(shipping_cost(D(3000), None))
        self.assertIsNone(shipping_cost(None, "宅配便"))

    def test_free_shipping_does_not_need_kind(self):
        self.assertEqual(shipping_cost(D(12000), None), D(0))


class MatchPrice(unittest.TestCase):
    def test_same_total(self):
        self.assertEqual(match_price(D(5406), D(500), D(0)), D(5906))
        self.assertEqual(match_price(D(5406), D(0), D(0)), D(5406))

    def test_unknown(self):
        self.assertIsNone(match_price(None, D(0), D(0)))
        self.assertIsNone(match_price(D(5406), None, D(0)))


class SettingsCheck(unittest.TestCase):
    def test_range(self):
        with self.assertRaises(ValueError):
            Settings(rate=D(100))
        with self.assertRaises(ValueError):
            Settings(rate=D(-1))
        with self.assertRaises(ValueError):
            Settings(amount=D("10.5"))
        Settings(rate=D("7.5"), amount=D(0))


if __name__ == "__main__":
    unittest.main()
