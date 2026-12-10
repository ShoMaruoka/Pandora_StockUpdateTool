"""並行確認の集計（testtools/cart_check.py、Task C8）。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "testtools"))

import cart_check  # noqa: E402
import cart_store as cs  # noqa: E402


class SplitTest(unittest.TestCase):
    def test_split_bounds(self):
        self.assertTrue(cart_check.is_split("LOST", "50"))
        self.assertTrue(cart_check.is_split("LOST", "68.75"))
        self.assertFalse(cart_check.is_split("LOST", "100"))
        self.assertFalse(cart_check.is_split("LOST", None))
        self.assertFalse(cart_check.is_split("WON", "31.25"))


class CollectTest(unittest.TestCase):
    def test_counts_from_saved_watch(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "a.db"
            now = datetime(2026, 12, 11, 2, 0, tzinfo=timezone(timedelta(hours=9)))
            states = {
                "B1": {"state": "LOST", "other_share": 100, "featured": None},
                "B2": {"state": "LOST", "other_share": 68.75, "featured": None},
                "B3": {"state": "WON", "other_share": 0, "featured": None},
            }
            cs.save_watch(db, started_at=now.isoformat(), finished_at=now.isoformat(), obs_date="2026-12-11", listings=[],
                          pricing={}, states=states, fees={}, counts={"minutes": 70.1}, status="成功")
            with closing(cart_check.sqlite3.connect(db)) as conn:
                days = cart_check.collect(conn, 14)
            self.assertEqual(len(days), 1)
            self.assertEqual((days[0]["states"]["LOST"], days[0]["splits"], days[0]["minutes"]), (2, ["B2"], 70.1))
            text = cart_check.render(days, True)
            self.assertIn("50.0%", text)
            self.assertIn("区分割れ: B2", text)

    def test_missing_file(self):
        self.assertEqual(cart_check.main(["--db", str(ROOT / "output" / "nothing.db")]), 1)


if __name__ == "__main__":
    unittest.main()
