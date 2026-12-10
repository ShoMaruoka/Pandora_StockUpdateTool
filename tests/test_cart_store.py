"""カート喪失・利益判定の SQLite（Task C5）。卸在庫チェックと同じファイルにテーブルを足す。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import alert_store  # noqa: E402
import cart_store as cs  # noqa: E402

D = Decimal


def listing(sku, asin="B1", price="1000", qty=5):
    return {"sku": sku, "name": "名前", "asin": asin, "jan": "", "price": D(price), "quantity": qty, "points": D(0),
            "shipping_group": "倉庫（メール便）", "shipping_kind": "メール便", "status": "Active", "active": True}


def state(name, seller="OTHER", price="900", share="100"):
    if name in ("UNKNOWN", "NO_FEATURED"):
        return {"state": name, "other_share": None, "featured": None, "error": "500" if name == "UNKNOWN" else None}
    return {"state": name, "other_share": D(share), "featured": {
        "seller_id": seller, "price": D(price), "shipping": D(0), "points": D(9), "fulfillment": "AFN", "share": D(100)}}


def save(path, day, states, listings=None, fees=None, pricing=None):
    return cs.save_watch(
        path, started_at=f"{day}T02:00:00+09:00", finished_at=f"{day}T03:20:00+09:00", obs_date=day,
        listings=listings or [listing("100")], pricing=pricing or {"100": {"asin": "B1", "price": D(1000), "shipping": D(0), "points": D(10)}},
        states=states, fees=fees or {}, counts={"asins": len(states)}, status="成功")


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data" / "wholesale_alert.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_keeps_decimals(self):
        save(self.path, "2026-12-10", {"B1": state("LOST", price="5406.5")}, fees={"100": {"price": D("5406.5"), "fee": D(562)}})
        watch = cs.load_watch(self.path, "2026-12-10")
        self.assertEqual(watch["listings"][0]["price"], D(1000))
        self.assertEqual(watch["listings"][0]["own_shipping"], D(0))
        self.assertEqual(watch["listings"][0]["own_points"], D(10))
        self.assertEqual(watch["states"]["B1"]["state"], "LOST")
        self.assertEqual(watch["states"]["B1"]["featured"]["price"], D("5406.5"))
        self.assertEqual(watch["states"]["B1"]["other_share"], D(100))
        self.assertEqual(watch["fees"]["100"]["fee"], D(562))
        self.assertEqual(watch["run"]["status"], "成功")

    def test_jan_listing_gets_asin_from_pricing(self):
        row = listing("200", asin="")
        save(self.path, "2026-12-10", {"B9": state("WON", seller="ME")}, listings=[row],
             pricing={"200": {"asin": "B9", "price": D(1000), "shipping": D(0), "points": D(0)}})
        self.assertEqual(cs.load_watch(self.path, "2026-12-10")["listings"][0]["asin"], "B9")

    def test_missing_pricing_is_unknown_not_zero(self):
        save(self.path, "2026-12-10", {"B1": state("LOST")}, pricing={"other": {"asin": "B1", "price": None, "shipping": None, "points": None}})
        row = cs.load_watch(self.path, "2026-12-10")["listings"][0]
        self.assertIsNone(row["own_shipping"])
        self.assertIsNone(row["own_points"])

    def test_unknown_and_no_featured(self):
        save(self.path, "2026-12-10", {"B1": state("UNKNOWN"), "B2": state("NO_FEATURED")})
        states = cs.load_watch(self.path, "2026-12-10")["states"]
        self.assertEqual(states["B1"]["state"], "UNKNOWN")
        self.assertEqual(states["B1"]["error"], "500")
        self.assertIsNone(states["B2"]["featured"])

    def test_same_day_rerun_replaces(self):
        save(self.path, "2026-12-10", {"B1": state("LOST"), "B2": state("LOST")})
        save(self.path, "2026-12-10", {"B1": state("WON", seller="ME")})
        watch = cs.load_watch(self.path, "2026-12-10")
        self.assertEqual(set(watch["states"]), {"B1"})
        self.assertEqual(watch["states"]["B1"]["state"], "WON")
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cart_run").fetchone()[0], 2)

    def test_no_watch(self):
        self.assertIsNone(cs.load_watch(self.path, "2026-12-10"))
        save(self.path, "2026-12-09", {"B1": state("WON")})
        self.assertIsNone(cs.load_watch(self.path, "2026-12-10"))

    def test_failure_is_kept_without_rows(self):
        cs.save_failure(self.path, started_at="2026-12-10T02:00:00+09:00", finished_at="2026-12-10T02:01:00+09:00",
                        obs_date="2026-12-10", error="出品レポートを取れませんでした")
        self.assertIsNone(cs.load_watch(self.path, "2026-12-10"))
        last = cs.last_run(self.path)
        self.assertEqual(last["status"], "失敗")
        self.assertIn("出品レポート", last["error"])

    def test_last_normal_skips_unknown_and_today(self):
        save(self.path, "2026-12-08", {"B1": state("WON", seller="ME"), "B2": state("LOST")})
        save(self.path, "2026-12-09", {"B1": state("UNKNOWN"), "B2": state("NO_FEATURED")})
        save(self.path, "2026-12-10", {"B1": state("LOST"), "B2": state("WON")})
        last = cs.last_normal(self.path, "2026-12-10")
        self.assertEqual(last["B1"], {"state": "WON", "at": "2026-12-08"})
        self.assertEqual(last["B2"], {"state": "NO_FEATURED", "at": "2026-12-09"})

    def test_prune_after_90_days(self):
        save(self.path, "2026-09-01", {"B1": state("WON")})
        save(self.path, "2026-12-10", {"B1": state("WON")})
        with closing(sqlite3.connect(self.path)) as conn:
            days = [r[0] for r in conn.execute("SELECT DISTINCT obs_date FROM cart_snapshot")]
        self.assertEqual(days, ["2026-12-10"])

    def test_does_not_touch_wholesale_tables(self):
        with closing(alert_store.open_db(self.path)) as conn, conn:
            conn.execute("INSERT INTO run (started_at, status) VALUES ('2026-12-10T07:30:00+09:00', '成功')")
        save(self.path, "2026-12-10", {"B1": state("WON")})
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM run").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
