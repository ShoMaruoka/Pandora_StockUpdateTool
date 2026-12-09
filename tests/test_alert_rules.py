"""卸在庫チェックの判定。現行 HTML（docs/卸在庫_緊急発注チェックツール.html）と同じ結果になることを確かめる。

番号は元仕様（docs/卸在庫_緊急発注管理ツール_仕様書.md）14 章の受入テスト。
"""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from alert_rules import (  # noqa: E402
    add_order_status,
    add_trends,
    add_warehouse_checks,
    calculate,
    date_shift,
    evaluate,
    js_round,
    order_counts,
    short_window_valid,
    snapshot,
    stock_item,
)

END = "2026-12-08"  # 集計終了日
STOCK_DATE = "2026-12-09"  # 在庫取得日
TODAY = "2026-12-09"


def stock_of(*items) -> dict:
    return {item["code"]: item for item in items}


def item(code="123456", g=0, h=0, i=None, j=None, name="テスト商品"):
    return stock_item(code=code, jan="4900000000000", name=name, spec="", supplier="仕入先", g=g, h=h, i=i, j=j)


def sold(sku: str, total: int, *, end: str = END, days: int = 7) -> list[dict]:
    """total 個を、集計期間の各日に 1 行ずつ割り振る（端数は最終日）。"""
    per_day, rest = divmod(total, days)
    orders = []
    for offset in range(days):
        q = per_day + (rest if offset == days - 1 else 0)
        if q:
            orders.append({"sku": sku, "name": "商品", "date": date_shift(end, offset - days + 1), "q": q})
    return orders


def run(stock: dict, orders: list[dict], *, history=None, share=50, target=7, days=7) -> dict:
    dates = sorted(o["date"] for o in orders)
    return evaluate(
        stock,
        orders,
        end=END,
        days=days,
        target=target,
        share=share,
        stock_date=STOCK_DATE,
        history=history or [],
        min_date=dates[0],
        max_date=dates[-1],
        today=TODAY,
    )


def only(result: dict, code: str = "123456") -> dict:
    return next(g for g in result["all"] if g["code"] == code)


class StockItemTest(unittest.TestCase):
    def test_t01_normal_item_ignores_i_and_j(self) -> None:
        g = item(g=3, h=4, i=50, j=60)
        self.assertFalse(g["special"])
        self.assertEqual(g["stock"], 7)

    def test_t02_special_item_adds_i_and_j(self) -> None:
        for name in ("スワレル 座面", "アルミワイヤーカート L", "ｽﾜﾚﾙ"):
            g = item(g=1, h=5, i=3, j=7, name=name)
            self.assertTrue(g["special"], name)
            self.assertEqual(g["stock"], 16)

    def test_unknown_warehouse_makes_stock_unknown(self) -> None:
        self.assertIsNone(item(g=None, h=5)["stock"])
        self.assertIsNone(item(g=1, h=5, i=None, j=7, name="スワレル")["stock"])
        # 通常商品は I・J が不明でも G＋H で決まる
        self.assertEqual(item(g=1, h=5, i=None, j=None)["stock"], 6)


class CalculateTest(unittest.TestCase):
    """第8.4節の算出例。N=7、T=7、P=50%、販売実数14個、日販2個。"""

    def check(self, g_item: dict, *, status, coverage, cap, short, yoko="", osaka=""):
        result = run(stock_of(g_item), sold("123456", 14))
        g = only(result)
        self.assertEqual(g["units"], 14)
        self.assertEqual(g["daily"], 2)
        self.assertEqual(g["needed"], 14)
        self.assertEqual(g["status"], status)
        self.assertEqual(g["coverage"], coverage)
        self.assertEqual(g["cap"], cap)
        self.assertEqual(g["short"], short)
        self.assertEqual(g["yokoCheck"], yoko)
        self.assertEqual(g["osakaCheck"], osaka)
        return result, g

    def test_t03_zero_stock_is_stockout(self) -> None:
        self.check(item(g=0, h=0), status="欠品", coverage=0, cap=0, short=14, yoko="入荷確認", osaka="入荷確認")

    def test_t04_nine_units_is_urgent(self) -> None:
        _, g = self.check(item(g=4, h=5), status="緊急", coverage=4.5, cap=9, short=5, yoko="発注・確保確認")
        self.assertEqual(g["reason"], "販売実績ベース")
        self.assertEqual(g["warehouseAction"], "横浜：発注・確保確認")

    def test_t05_exactly_five_days_is_not_urgent(self) -> None:
        result, g = self.check(item(g=5, h=5), status="対象外", coverage=5, cap=10, short=4)
        self.assertEqual(result["alerts"], [])
        self.assertEqual(g["warehouseAction"], "全体在庫を確認")

    def test_t06_yokohama_empty_is_warehouse_urgent(self) -> None:
        result, g = self.check(item(g=0, h=25), status="倉庫別緊急", coverage=12.5, cap=14, short=0, yoko="入荷確認")
        self.assertEqual(g["reason"], "倉庫別在庫僅少・欠品")
        self.assertEqual([x["code"] for x in result["alerts"]], ["123456"])

    def test_t07_osaka_empty_is_warehouse_urgent(self) -> None:
        self.check(item(g=25, h=0), status="倉庫別緊急", coverage=12.5, cap=14, short=0, osaka="入荷確認")

    def test_special_item_warehouse_split(self) -> None:
        _, g = self.check(
            item(g=1, h=5, i=3, j=7, name="スワレル"),
            status="倉庫別緊急",
            coverage=8,
            cap=14,
            short=0,
            yoko="発注・確保確認",
        )
        self.assertEqual(g["osaka"], 8)  # 八尾＋八尾2。西は入れない
        self.assertEqual(g["osakaDays"], 8)

    def test_unknown_stock_is_not_an_alert(self) -> None:
        result = run(stock_of(item(g=None, h=5)), sold("123456", 14))
        g = only(result)
        self.assertEqual(g["status"], "在庫要確認")
        self.assertIsNone(g["coverage"])
        self.assertIsNone(g["cap"])
        self.assertIsNone(g["short"])
        self.assertEqual(result["alerts"], [])
        self.assertEqual([x["code"] for x in result["invalid"]], ["123456"])

    def test_yokohama_share_changes_warehouse_days(self) -> None:
        result = run(stock_of(item(g=6, h=20)), sold("123456", 14), share=80)
        g = only(result)
        self.assertAlmostEqual(g["yokoDays"], 6 / 1.6)
        self.assertEqual(g["yokoCheck"], "発注・確保確認")
        self.assertEqual(result["share"], 80)


class MatchingTest(unittest.TestCase):
    def test_t09_exact_match_wins_over_set_multiplier(self) -> None:
        stock = stock_of(item(code="123456", g=50, h=50), item(code="123456x2", g=50, h=50))
        orders = sold("123456", 7) + sold("123456x2", 7)
        result = calculate(stock, orders, END, 7, 5, 7)
        self.assertEqual(only(result, "123456")["units"], 7)
        self.assertEqual(only(result, "123456x2")["units"], 7)

    def test_t09_set_multiplier_needs_base_code(self) -> None:
        stock = stock_of(item(code="123456", g=50, h=50))
        orders = sold("123456", 3) + sold("123456x2", 4) + sold("654321X3", 2)
        result = calculate(stock, orders, END, 7, 5, 7)
        g = only(result)
        self.assertEqual(g["units"], 3 + 4 * 2)
        self.assertEqual(g["ordered"], 7)
        self.assertEqual(g["sku"], "123456 / 123456x2")
        self.assertEqual(result["unknown"], [{"sku": "654321X3", "name": "商品", "qty": 2, "reason": "定番在庫に該当WebCDなし"}])

    def test_t10_slash_and_unknown_sku_are_unmatched(self) -> None:
        stock = stock_of(item(code="123456", g=50, h=50))
        orders = sold("123456/3", 2) + sold("999999", 5) + sold("123456-1", 1)
        result = calculate(stock, orders, END, 7, 5, 7)
        self.assertEqual(result["all"], [])
        self.assertEqual(
            [(u["sku"], u["qty"], u["reason"]) for u in result["unknown"]],
            [
                ("999999", 5, "定番在庫に該当WebCDなし"),
                ("123456/3", 2, "分割・セット換算要確認"),
                ("123456-1", 1, "定番在庫に該当WebCDなし"),
            ],
        )

    def test_t12_period_includes_both_ends_only(self) -> None:
        stock = stock_of(item(code="123456", g=50, h=50))
        orders = [
            {"sku": "123456", "name": "商品", "date": "2026-12-01", "q": 100},
            {"sku": "123456", "name": "商品", "date": "2026-12-02", "q": 1},
            {"sku": "123456", "name": "商品", "date": "2026-12-08", "q": 2},
            {"sku": "123456", "name": "商品", "date": "2026-12-09", "q": 100},
        ]
        result = calculate(stock, orders, END, 7, 5, 7)
        self.assertEqual((result["start"], result["end"]), ("2026-12-02", "2026-12-08"))
        self.assertEqual(only(result)["units"], 3)
        self.assertEqual((result["rows"], result["qty"], result["matchedQty"]), (2, 3, 3))


class TrendTest(unittest.TestCase):
    def test_t13_recent_surge_adds_reason_only(self) -> None:
        # 7日で7個（日販1）のうち、直近3日で6個（日販2）
        orders = [{"sku": "123456", "name": "商品", "date": d, "q": 1} for d in ("2026-12-02",)]
        orders += [{"sku": "123456", "name": "商品", "date": d, "q": 2} for d in ("2026-12-06", "2026-12-07", "2026-12-08")]
        result = run(stock_of(item(g=50, h=50)), orders)
        g = only(result)
        self.assertEqual(g["shortDaily"], 2)
        self.assertEqual(g["status"], "対象外")
        self.assertEqual(g["needed"], 7)
        self.assertEqual(g["reason"], "直近3日販売急増")

    def test_surge_is_hidden_when_window_is_not_complete(self) -> None:
        self.assertTrue(short_window_valid(END, "2026-12-02", END, TODAY))
        self.assertFalse(short_window_valid(END, "2026-12-07", END, TODAY))  # 直近3日の初日より後から
        self.assertFalse(short_window_valid(END, "2026-12-01", "2026-12-07", TODAY))  # 終了日のデータが無い
        self.assertFalse(short_window_valid(TODAY, "2026-12-01", TODAY, TODAY))  # 今日は途中

    def test_t14_falling_stock_makes_urgent(self) -> None:
        history = [
            {"date": "2026-12-07", "stock": {"123456": 30}},
            {"date": "2026-12-08", "stock": {"123456": 20}},
        ]
        result = run(stock_of(item(g=5, h=5)), sold("123456", 7), history=history)
        g = only(result)
        self.assertEqual(g["delta"], -10)
        self.assertEqual(g["decline"], 10)
        self.assertEqual(g["trendCoverage"], 1)
        self.assertEqual(g["status"], "緊急")
        self.assertEqual(g["reason"], "卸在庫減少")
        self.assertEqual(result["prevStockDate"], "2026-12-08")

    def test_trend_needs_two_days_span_and_strict_fall(self) -> None:
        cases = [
            [{"date": "2026-12-08", "stock": {"123456": 20}}],  # 1点だけ
            [{"date": "2026-12-07", "stock": {"123456": 20}}, {"date": "2026-12-08", "stock": {"123456": 20}}],  # 横ばい
            [{"date": "2026-12-01", "stock": {"123456": 90}}, {"date": "2026-12-08", "stock": {"123456": 20}}],  # 7日より前
        ]
        for history in cases:
            g = only(run(stock_of(item(g=5, h=5)), sold("123456", 7), history=history))
            self.assertIsNone(g["decline"], history)
            self.assertEqual(g["status"], "対象外")

    def test_unknown_history_value_gives_no_delta(self) -> None:
        history = [{"date": "2026-12-08", "stock": {"123456": None}}]
        g = only(run(stock_of(item(g=5, h=5)), sold("123456", 7), history=history))
        self.assertIsNone(g["delta"])

    def test_urgent_by_sales_and_trend_joins_reasons(self) -> None:
        history = [
            {"date": "2026-12-06", "stock": {"123456": 30}},
            {"date": "2026-12-08", "stock": {"123456": 20}},
        ]
        g = only(run(stock_of(item(g=2, h=2)), sold("123456", 7), history=history))
        self.assertEqual(g["status"], "緊急")
        self.assertEqual(g["reason"], "販売実績ベース＋卸在庫減少")

    def test_snapshot_keeps_all_stock_and_matched_sales(self) -> None:
        stock = stock_of(item(code="123456", g=5, h=5), item(code="222222", g=None, h=1))
        result = run(stock, sold("123456", 7))
        snap = snapshot(stock, result, STOCK_DATE)
        self.assertEqual(snap["stock"], [["123456", 10], ["222222", None]])
        self.assertEqual(snap["sales"], [["123456", 7]])
        self.assertEqual((snap["start"], snap["end"], snap["alerts"]), ("2026-12-02", END, 0))


class OrderingTest(unittest.TestCase):
    def test_alerts_are_sorted_by_status_then_days_then_sales(self) -> None:
        stock = stock_of(
            item(code="100001", g=0, h=25),  # 倉庫別緊急（横浜 0 日）
            item(code="100002", g=4, h=5),  # 緊急（横浜 4 日）
            item(code="100003", g=0, h=0),  # 欠品
            item(code="100004", g=2, h=2),  # 緊急（横浜 2 日）
            item(code="100005", g=0, h=0),  # 欠品、販売が多い
        )
        orders = sold("100001", 14) + sold("100002", 14) + sold("100003", 14) + sold("100004", 14) + sold("100005", 21)
        result = run(stock, orders)
        self.assertEqual(
            [(g["status"], g["code"]) for g in result["alerts"]],
            [("欠品", "100005"), ("欠品", "100003"), ("緊急", "100004"), ("緊急", "100002"), ("倉庫別緊急", "100001")],
        )


class OrderStatusTest(unittest.TestCase):
    """発注状況（入荷待ちなど）。仕様 docs/卸在庫チェック_仕様.md の「発注状況」の表。日販 2、目標必要数 14。"""

    def status_of(self, g_item: dict, backlog: dict | None, *, stock_date: str = STOCK_DATE) -> dict:
        result = run(stock_of(g_item), sold("123456", 14))
        add_order_status(result, {} if backlog is None else {"123456": backlog}, stock_date)
        return only(result)

    def test_no_backlog_and_short_needs_order(self) -> None:
        g = self.status_of(item(g=4, h=5), None)
        self.assertEqual((g["orderStatus"], g["backlog"], g["shortAfter"]), ("要発注", 0, 5))
        self.assertIsNone(g["dueDate"])

    def test_backlog_covers_target_is_awaiting(self) -> None:
        g = self.status_of(item(g=4, h=5), {"qty": {"g": 3, "h": 2}, "due": {"g": "2026-12-11"}})
        self.assertEqual((g["orderStatus"], g["backlog"], g["shortAfter"]), ("入荷待ち", 5, 0))
        self.assertEqual((g["backlogYoko"], g["backlogOsaka"], g["dueDate"], g["dueYoko"]), (3, 2, "2026-12-11", "2026-12-11"))
        self.assertEqual(g["orderNote"], "")
        self.assertEqual(g["status"], "緊急")  # 判定は変えない

    def test_backlog_one_short_is_additional_order(self) -> None:
        g = self.status_of(item(g=4, h=5), {"qty": {"g": 4}})
        self.assertEqual((g["orderStatus"], g["shortAfter"]), ("追加発注", 1))

    def test_overdue_backlog(self) -> None:
        g = self.status_of(item(g=0, h=0), {"qty": {"h": 20}, "due": {"h": "2026-12-08"}})
        self.assertEqual(g["orderStatus"], "納期超過")
        same_day = self.status_of(item(g=0, h=0), {"qty": {"h": 20}, "due": {"h": STOCK_DATE}})
        self.assertEqual(same_day["orderStatus"], "入荷待ち")

    def test_unknown_stock_or_backlog_needs_check(self) -> None:
        self.assertEqual(self.status_of(item(g=None, h=5), None)["orderStatus"], "要確認")
        g = self.status_of(item(g=4, h=5), {"qty": {"g": None, "h": 9}})
        self.assertEqual(g["orderStatus"], "要確認")
        self.assertIsNone(g["backlog"])
        self.assertIsNone(g["shortAfter"])
        negative = self.status_of(item(g=4, h=5), {"qty": {"g": -1, "h": 9}})
        self.assertEqual(negative["orderStatus"], "要確認")

    def test_enough_stock_is_within_stock(self) -> None:
        g = self.status_of(item(g=0, h=25), None)  # 倉庫別のみ緊急
        self.assertEqual((g["orderStatus"], g["shortAfter"]), ("在庫内", 0))

    def test_normal_item_ignores_i_and_j_backlog(self) -> None:
        g = self.status_of(item(g=4, h=5), {"qty": {"i": 50, "j": 50}})
        self.assertEqual((g["orderStatus"], g["backlog"]), ("要発注", 0))

    def test_special_item_counts_all_four_warehouses(self) -> None:
        g = self.status_of(item(g=0, h=0, i=0, j=0, name="スワレル"), {"qty": {"i": 10, "j": 4}, "due": {"i": "2026-12-12", "j": "2026-12-10"}})
        self.assertEqual((g["orderStatus"], g["backlog"], g["backlogOsaka"], g["backlogWest"]), ("入荷待ち", 14, 10, 4))
        self.assertEqual((g["dueDate"], g["dueOsaka"], g["dueWest"]), ("2026-12-10", "2026-12-12", "2026-12-10"))

    def test_due_after_stock_runs_out_adds_note(self) -> None:
        # 在庫 9、日販 2 で 4.5 日分。希望納期が 12/14（5 日後）なら、入荷前に切れる見込み
        late = self.status_of(item(g=4, h=5), {"qty": {"h": 10}, "due": {"h": "2026-12-14"}})
        self.assertEqual(late["orderNote"], "希望納期までに在庫が切れる見込み")
        soon = self.status_of(item(g=4, h=5), {"qty": {"h": 10}, "due": {"h": "2026-12-13"}})
        self.assertEqual(soon["orderNote"], "")
        stockout = self.status_of(item(g=0, h=0), {"qty": {"h": 20}, "due": {"h": "2026-12-10"}})
        self.assertEqual(stockout["orderNote"], "希望納期までに在庫が切れる見込み")

    def test_counts(self) -> None:
        stock = stock_of(item(code="100001", g=0, h=0), item(code="100002", g=4, h=5), item(code="100003", g=0, h=25), item(code="100004", g=2, h=2))
        result = run(stock, sold("100001", 14) + sold("100002", 14) + sold("100003", 14) + sold("100004", 14))
        add_order_status(
            result,
            {"100002": {"qty": {"g": 10}}, "100004": {"qty": {"g": 1}, "due": {"g": "2026-12-01"}}},
            STOCK_DATE,
        )
        self.assertEqual(
            order_counts(result["alerts"]),
            {"order_needed": 1, "overdue": 1, "awaiting": 1, "check": 0, "within": 1},
        )


class JsNumberTest(unittest.TestCase):
    def test_round_matches_math_round(self) -> None:
        self.assertEqual(js_round(None), "")
        self.assertEqual(js_round(4.5), 4.5)
        self.assertEqual(js_round(1 / 3), 0.33)
        self.assertEqual(js_round(0.125), 0.13)  # JS は 0.5 を切り上げる（Python の round は 0.12）
        self.assertEqual(js_round(-0.125), -0.12)
        self.assertTrue(math.isinf(js_round(math.inf)))

    def test_zero_sales_rate_follows_javascript_division(self) -> None:
        # 123456x0 の販売は、日販 0 になる（HTML では在庫日数 Infinity）
        stock = stock_of(item(code="123456", g=5, h=5))
        result = calculate(stock, sold("123456x0", 7), END, 7, 5, 7)
        g = only(result)
        self.assertEqual(g["daily"], 0)
        self.assertTrue(math.isinf(g["coverage"]))
        self.assertEqual(g["status"], "対象外")


if __name__ == "__main__":
    unittest.main()
