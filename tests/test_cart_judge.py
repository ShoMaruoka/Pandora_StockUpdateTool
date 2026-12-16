"""カート喪失・利益判定の朝の処理（Task C6）と原価の読み取り。販売管理・Amazon には接続しない。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import closing
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import cart_store as cs  # noqa: E402
from alert_files import JST  # noqa: E402
from cart_cost import read_costs, split_sku  # noqa: E402
from cart_judge import message, morning  # noqa: E402
from cart_profit import Settings  # noqa: E402

D = Decimal


class FakeCursor:
    """SQL の種類で答える。ITEM_SQL は T410商品、ESTIMATE_SQL は T721見積明細。"""

    def __init__(self, items=None, estimates=None):
        self.items = items or {}
        self.estimates = estimates or {}
        self.calls = []
        self.result = []

    def execute(self, sql, params=None):
        params = list(params or [])
        self.calls.append((sql, params))
        if "T721見積明細" in sql:
            self.result = [(n, *line) for n in params for line in self.estimates.get(n, [])]
        else:
            self.result = [(code, *self.items[code]) for code in params if code in self.items]

    def fetchall(self):
        return self.result


class Costs(unittest.TestCase):
    def test_split(self):
        self.assertEqual(split_sku("465370x3"), ("465370", 3))
        self.assertEqual(split_sku("465370"), ("465370", 1))
        self.assertIsNone(split_sku("427112/3"))
        self.assertIsNone(split_sku("465370x0"))

    def test_item_with_zero_cost(self):
        cursor = FakeCursor(items={"100": (D(0), 1, D(10))})
        self.assertEqual(read_costs(cursor, ["100"])["100"]["reason"], "商品マスタの原単価が 0")

    def test_item_and_set(self):
        cursor = FakeCursor(items={"465370": (D(300), 806, D("10.00"))})
        costs = read_costs(cursor, ["465370", "465370x6"])
        self.assertEqual(costs["465370x6"]["parts"], [(D(300), 6, 806)])
        self.assertEqual(costs["465370x6"]["tax_rate"], D(10))
        self.assertIsNone(costs["465370x6"]["reason"])
        self.assertEqual(len(cursor.calls), 1)  # 全部商品マスタにあれば見積は読まない
        self.assertIn("?", cursor.calls[0][0])
        self.assertNotIn("465370", cursor.calls[0][0])  # 値は SQL に埋め込まない

    def test_registered_quantity(self):
        # 2026-12-16 担当者決定（PANDORA HUB Ver2.1 の H1）: 出荷単位数が 2 以上の 9 SKU は登録した数量で計算する
        jelly = ["373366", "373370", "373371", "373372", "427113", "493561"]
        items = {code: (D(92), 662, D(8)) for code in jelly + ["427114"]}
        items["494592"] = (D(650), 1, D(10))
        items["530332"] = (D(520), 1, D(8))
        expected = {**{sku: 2208 for sku in jelly}, "427114x24": 2208, "494592": 650, "530332x4": 2080}
        costs = read_costs(FakeCursor(items=items), list(expected))
        for sku, amount in expected.items():
            with self.subTest(sku=sku):
                (cost, quantity, _maker), = costs[sku]["parts"]
                self.assertEqual(cost * quantity, D(amount))

    def test_registered_quantity_is_per_sku(self):
        # 登録は SKU の完全一致。同じ商品の別の SKU（登録なし）は、今までどおり x数字 だけを見る
        costs = read_costs(FakeCursor(items={"373366": (D(92), 662, D(8))}), ["373366x2"])
        self.assertEqual(costs["373366x2"]["parts"], [(D(92), 2, 662)])

    def test_estimate(self):
        cursor = FakeCursor(estimates={"2046513": [("4901577033285", 1, D(127), 1, D(8), D(120)), ("4901577033292", 2, D(127), 806, D(8), D(120))]})
        cost = read_costs(cursor, ["2046513"])["2046513"]
        self.assertEqual(cost["kind"], "見積")
        self.assertEqual(cost["parts"], [(D(127), 1, 1), (D(127), 2, 806)])
        self.assertEqual(cost["tax_rate"], D(8))
        sql = cursor.calls[1][0]
        self.assertIn("'1', '2', '5'", sql)
        self.assertIn("0020000000000", sql)

    def test_zero_master_cost_uses_line_cost(self):
        # 2026-12-10 担当者決定: 商品マスタの原単価が 0 の行（汎用の商品CD など）は、明細の原単価を使う
        cursor = FakeCursor(estimates={"2020554": [
            ("0030000000000", 1, D(0), None, D(10), D(4500)),
            ("4900000000001", 2, D(300), 1012, D(10), D(280)),
        ]})
        cost = read_costs(cursor, ["2020554"])["2020554"]
        self.assertIsNone(cost["reason"])
        self.assertEqual(cost["parts"], [(D(4500), 1, None), (D(300), 2, 1012)])  # マスタに値があればマスタ
        self.assertEqual(cost["note"], "見積明細の原単価を使用（0030000000000）")

    def test_estimate_problems(self):
        cursor = FakeCursor(estimates={
            "2000001": [("490", 1, None, None, None, D(100))],
            "2000002": [("491", 1, D(100), 1, D(8), D(100)), ("492", 1, D(100), 1, D(10), D(100))],
            "2000003": [("0030000000000", 1, D(0), None, D(10), D(0))],
        })
        costs = read_costs(cursor, ["2000001", "2000002", "2000003", "9999999", "427112/3"])
        self.assertEqual(costs["2000003"]["reason"], "構成商品の原単価が 0（0030000000000）")
        self.assertEqual(costs["2000001"]["reason"], "構成商品が商品マスタに無い")
        self.assertEqual(costs["2000002"]["reason"], "構成商品の税率が混在")
        self.assertEqual(costs["9999999"]["reason"], "商品マスタ・見積に無い")
        self.assertIn("分割", costs["427112/3"]["reason"])


def listing(sku, asin, price="5000", qty=3, kind="宅配便"):
    return {"sku": sku, "name": "商品" + sku, "asin": asin, "jan": "", "price": D(price), "quantity": qty, "points": D(0),
            "shipping_group": "", "shipping_kind": kind, "status": "Active", "active": True}


def state(name, price="4400"):
    if name in ("UNKNOWN", "NO_FEATURED"):
        return {"state": name, "other_share": None, "featured": None}
    seller = "ME" if name == "WON" else "OTHER"
    return {"state": name, "other_share": D(0 if name == "WON" else 100), "featured": {
        "seller_id": seller, "price": D(price), "shipping": D(0), "points": D(0), "fulfillment": "AFN", "share": D(100)}}


def save(db, day, states, listings, fees=None, status="成功"):
    pricing = {r["sku"]: {"asin": r["asin"], "price": r["price"], "shipping": D(0), "points": D(0)} for r in listings}
    cs.save_watch(db, started_at=f"{day}T02:00:00+09:00", finished_at=f"{day}T03:20:00+09:00", obs_date=day,
                  listings=listings, pricing=pricing, states=states, fees=fees or {}, counts={}, status=status)


DAY1, DAY2, DAY3 = "2026-12-09", "2026-12-10", "2026-12-11"


def at(day):
    return datetime.fromisoformat(day + "T07:30:00").replace(tzinfo=JST)


class Morning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "wholesale_alert.db"
        # 原価 3,000 円 ÷ 0.95 = 3,157.89…、税 10%、宅配便 500 円
        self.cursor = FakeCursor(items={"100": (D(3000), 1, D(10)), "200": (D(100), 1, D(10))})
        self.listings = [listing("100", "A"), listing("100x2", "A", price="9800"), listing("200", "B")]

    def tearDown(self):
        self.tmp.cleanup()

    def run_day(self, day, save_result=True, settings=Settings()):
        return morning(self.db, self.cursor, today=day, now=at(day), settings=settings, save=save_result)

    def test_new_loss_and_profit(self):
        save(self.db, DAY1, {"A": state("WON"), "B": state("WON")}, self.listings)
        self.run_day(DAY1)
        save(self.db, DAY2, {"A": state("LOST"), "B": state("WON")}, self.listings,
             fees={"100": {"price": D(4400), "fee": D(400)}})
        cart = self.run_day(DAY2)
        self.assertEqual(cart["status"], "ok")
        self.assertEqual(cart["counts"]["new"], 1)
        self.assertEqual(cart["counts"]["continued"], 0)
        rows = {r["sku"]: r for r in cart["rows"]}
        self.assertEqual(set(rows), {"100", "100x2"})  # C27: ASIN 1 件、SKU ごと
        one = rows["100"]
        # R = 4,000、仕入 3,157.89、手数料 400、送料 500 → L = −57.89
        self.assertEqual(one["sales"], 4000)
        self.assertEqual(one["profit"], -58)
        self.assertEqual(one["judge"], "赤字")
        self.assertTrue(one["isNew"])
        self.assertEqual(one["lastWon"], DAY1)
        # 100x2 は手数料の見積が無い → 判定不可（0 にしない）
        self.assertEqual(rows["100x2"]["judge"], "判定不可")
        self.assertIn("手数料", rows["100x2"]["reasons"])
        self.assertIn("カート喪失 未対応 1（新規 1／継続 0）", message(cart))

    def test_continue_and_resolve(self):
        save(self.db, DAY1, {"A": state("WON")}, self.listings)
        self.run_day(DAY1)
        save(self.db, DAY2, {"A": state("LOST")}, self.listings)
        self.run_day(DAY2)
        save(self.db, DAY3, {"A": state("LOST")}, self.listings)
        cart = self.run_day(DAY3)
        self.assertEqual((cart["counts"]["new"], cart["counts"]["continued"]), (0, 1))
        self.assertFalse(cart["rows"][0]["isNew"])
        save(self.db, "2026-12-12", {"A": state("WON")}, self.listings)
        cart = self.run_day("2026-12-12")
        self.assertEqual(cart["rows"], [])
        self.assertEqual(cart["counts"]["resolved"], 1)
        self.assertEqual(cs.load_open_cases(self.db), {})

    def test_same_day_rerun(self):
        save(self.db, DAY1, {"A": state("WON")}, self.listings)
        self.run_day(DAY1)
        save(self.db, DAY2, {"A": state("LOST")}, self.listings)
        self.run_day(DAY2)
        cart = self.run_day(DAY2)
        self.assertEqual(cart["counts"]["new"], 1)
        self.assertEqual(len(cs.load_open_cases(self.db)), 1)

    # ---- 休業日の観測を 1 日ずつたどる（2026-12-11 の不具合: 朝の判定は営業日だけなので、土日に失った商品が案件にならなかった）
    FRI, SAT, SUN, MON, TUE, WED = "2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15", "2026-12-16"

    def friday_won(self):
        save(self.db, self.FRI, {"A": state("WON"), "B": state("WON")}, self.listings)
        self.run_day(self.FRI)

    def test_loss_on_holiday_is_new_on_monday(self):
        self.friday_won()
        save(self.db, self.SAT, {"A": state("LOST"), "B": state("WON")}, self.listings)  # 朝の判定は動かない
        save(self.db, self.SUN, {"A": state("LOST"), "B": state("WON")}, self.listings)
        save(self.db, self.MON, {"A": state("LOST"), "B": state("LOST")}, self.listings)
        cart = self.run_day(self.MON)
        self.assertEqual((cart["counts"]["new"], cart["counts"]["continued"]), (2, 0))
        rows = {r["sku"]: r for r in cart["rows"]}
        self.assertEqual(rows["100"]["firstSeen"][:10], self.SAT)  # 喪失を確認した観測日
        self.assertEqual(rows["100"]["lastWon"], self.FRI)
        self.assertEqual(rows["200"]["firstSeen"][:10], self.MON)
        self.assertTrue(all(r["isNew"] for r in cart["rows"]))
        self.assertIn("新規 2", message(cart))
        # 次の営業日は継続
        save(self.db, self.TUE, {"A": state("LOST"), "B": state("LOST")}, self.listings)
        cart = self.run_day(self.TUE)
        self.assertEqual((cart["counts"]["new"], cart["counts"]["continued"]), (0, 2))

    def test_lost_and_won_back_during_holiday(self):
        self.friday_won()
        save(self.db, self.SAT, {"A": state("LOST")}, self.listings)
        save(self.db, self.SUN, {"A": state("WON")}, self.listings)
        save(self.db, self.MON, {"A": state("WON")}, self.listings)
        cart = self.run_day(self.MON)
        self.assertEqual(cart["rows"], [])
        self.assertEqual(cart["counts"]["resolved"], 1)
        self.assertEqual(cs.load_open_cases(self.db), {})
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT first_seen, resolved_at FROM cart_loss_case").fetchall(),
                             [(self.SAT + "T02:00:00+09:00", self.SUN + "T02:00:00+09:00")])

    def test_rerun_after_holiday_does_not_double(self):
        self.friday_won()
        save(self.db, self.SAT, {"A": state("LOST")}, self.listings)
        save(self.db, self.SUN, {"A": state("WON")}, self.listings)
        save(self.db, self.MON, {"A": state("LOST")}, self.listings)
        first = self.run_day(self.MON)
        again = self.run_day(self.MON)  # 同じ日の再実行（--force）
        self.assertEqual((first["counts"], again["counts"]), (first["counts"], first["counts"]))
        self.assertEqual(again["counts"]["new"], 1)
        self.assertEqual(again["counts"]["resolved"], 1)  # 土曜の案件は日曜に解消、月曜にまた喪失
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cart_loss_case").fetchone(), (2,))

    def test_day_without_morning_run_is_caught_next_morning(self):
        self.friday_won()
        save(self.db, self.MON, {"A": state("WON")}, self.listings)
        self.run_day(self.MON)
        save(self.db, self.TUE, {"A": state("LOST")}, self.listings)  # 火曜の朝の処理が失敗して動かなかった
        save(self.db, self.WED, {"A": state("LOST")}, self.listings)
        cart = self.run_day(self.WED)
        self.assertEqual(cart["counts"]["new"], 1)
        self.assertEqual(cart["rows"][0]["firstSeen"][:10], self.TUE)

    def test_failed_night_during_holiday_is_skipped(self):
        self.friday_won()
        cs.save_failure(self.db, started_at=self.SAT + "T02:00:00+09:00", finished_at=self.SAT + "T02:01:00+09:00",
                        obs_date=self.SAT, error="出品レポートを取れませんでした")
        save(self.db, self.SUN, {"A": state("LOST")}, self.listings)
        save(self.db, self.MON, {"A": state("LOST")}, self.listings)
        cart = self.run_day(self.MON)
        self.assertEqual(cart["counts"]["new"], 1)
        self.assertEqual(cart["rows"][0]["firstSeen"][:10], self.SUN)

    def test_first_morning_after_old_exe(self):
        """前の exe（たどった日を残さない）が金曜の朝に動いていても、月曜に土日をたどる。"""
        save(self.db, self.THU, {"A": state("WON")}, self.listings)
        save(self.db, self.FRI, {"A": state("LOST")}, self.listings)
        self.run_day(self.FRI)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM cart_judge_run")
            conn.execute("UPDATE cart_loss_case SET first_seen = ?", (self.FRI + "T07:30:00+09:00",))  # 前の exe は朝の時刻
        save(self.db, self.SAT, {"A": state("LOST"), "B": state("WON")}, self.listings)
        save(self.db, self.SUN, {"A": state("LOST"), "B": state("LOST")}, self.listings)
        save(self.db, self.MON, {"A": state("LOST"), "B": state("LOST")}, self.listings)
        cart = self.run_day(self.MON)
        self.assertEqual((cart["counts"]["new"], cart["counts"]["continued"]), (1, 1))  # B は日曜の喪失で新規、A は金曜から継続
        self.assertEqual({r["sku"]: r["isNew"] for r in cart["rows"]}["200"], True)

    THU = "2026-12-10"

    def test_dry_run_does_not_save_cases(self):
        save(self.db, DAY1, {"A": state("WON")}, self.listings)
        self.run_day(DAY1)
        save(self.db, DAY2, {"A": state("LOST")}, self.listings)
        cart = self.run_day(DAY2, save_result=False)
        self.assertEqual(cart["counts"]["new"], 1)
        self.assertEqual(cs.load_open_cases(self.db), {})

    def test_c20_missing_watch_is_stale(self):
        save(self.db, DAY1, {"A": state("WON")}, self.listings)
        self.run_day(DAY1)
        save(self.db, DAY2, {"A": state("LOST")}, self.listings, fees={"100": {"price": D(4400), "fee": D(400)}})
        self.run_day(DAY2)
        cs.save_failure(self.db, started_at=DAY3 + "T02:00:00+09:00", finished_at=DAY3 + "T02:01:00+09:00",
                        obs_date=DAY3, error="出品レポートを取れませんでした")
        cart = self.run_day(DAY3)
        self.assertEqual(cart["status"], "stale")
        self.assertEqual(cart["obsDate"], DAY2)
        self.assertEqual(cart["lastRun"]["status"], "失敗")
        self.assertEqual(cart["counts"]["continued"], 1)  # 案件は残す
        self.assertTrue(all(r["judge"] == "判定不可" for r in cart["rows"]))
        self.assertTrue(all("カート情報が古い" in r["reasons"] for r in cart["rows"]))
        self.assertIn("更新できませんでした", message(cart))

    def test_unknown_today_keeps_case(self):
        save(self.db, DAY1, {"A": state("WON")}, self.listings)
        self.run_day(DAY1)
        save(self.db, DAY2, {"A": state("LOST")}, self.listings)
        self.run_day(DAY2)
        save(self.db, DAY3, {"A": state("UNKNOWN")}, self.listings, status="一部失敗")
        cart = self.run_day(DAY3)
        self.assertEqual(cart["status"], "partial")
        self.assertEqual(cart["counts"]["stale"], 1)
        self.assertEqual(cart["rows"][0]["judge"], "判定不可")

    def test_no_watch_at_all(self):
        cart = self.run_day(DAY1)
        self.assertEqual(cart["status"], "stale")
        self.assertEqual(cart["rows"], [])
        self.assertEqual(self.cursor.calls, [])

    def test_unknown_cost_named(self):
        self.cursor = FakeCursor()
        save(self.db, DAY1, {"B": state("WON")}, self.listings)
        self.run_day(DAY1)
        save(self.db, DAY2, {"B": state("LOST")}, self.listings)
        row = self.run_day(DAY2)["rows"][0]
        self.assertEqual(row["judge"], "判定不可")
        self.assertIn("原価（商品マスタ・見積に無い）", row["reasons"])

    def test_profitable(self):
        save(self.db, DAY1, {"B": state("WON")}, self.listings)
        self.run_day(DAY1)
        save(self.db, DAY2, {"B": state("LOST", price="2200")}, self.listings,
             fees={"200": {"price": D(2200), "fee": D(208)}})
        row = self.run_day(DAY2)["rows"][0]
        # R = 2,000、仕入 105.26、手数料 208、送料 500 → L = 1,186.74
        self.assertEqual(row["judge"], "変更可")
        self.assertEqual(row["profit"], 1187)
        self.assertEqual(row["rate"], 59.34)
        self.assertLessEqual(row["minPrice"], 2200)


if __name__ == "__main__":
    unittest.main()
