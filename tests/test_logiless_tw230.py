"""TW230 を台帳にした差分取り。DB へは接続しない。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from logiless_tw230 import (  # noqa: E402
    DONE,
    EXISTING_ORDERS_SQL,
    EXISTS,
    PENDING,
    STATE_SQL,
    customer_order_key,
    judge_state,
    read_import_states,
    read_states,
    split_new,
)


class FakeCursor:
    def __init__(self, rows) -> None:
        self.rows = rows
        self.calls = []

    def execute(self, sql, *params) -> None:
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows


class Tw230Test(unittest.TestCase):
    def test_select_only(self) -> None:
        self.assertTrue(STATE_SQL.strip().upper().startswith("SELECT"))
        for word in ("INSERT", "UPDATE", "DELETE", "EXEC"):
            self.assertNotIn(word, STATE_SQL.upper())

    def test_judge_state(self) -> None:
        self.assertEqual(judge_state(3, 0), DONE)
        self.assertEqual(judge_state(1, 2), DONE)  # SP は受注番号のある行があれば作成済みとみなす
        self.assertEqual(judge_state(0, 2), PENDING)
        self.assertIsNone(judge_state(0, 0))

    def test_char_padding_is_trimmed(self) -> None:
        cursor = FakeCursor([("210619-1   ", 2, 0), ("431717-2", 0, 1)])
        states = read_import_states(cursor, ["210619-1", "431717-2", "pandora-3"])
        self.assertEqual(states, {"210619-1": DONE, "431717-2": PENDING})
        self.assertEqual(cursor.calls[0][1], ("210619-1", "431717-2", "pandora-3"))

    def test_customer_order_key_follows_so9610(self) -> None:
        self.assertEqual(customer_order_key("210619-20261202-0354723748"), "0354723748")  # 楽天
        self.assertEqual(customer_order_key("431717-20261202-0000000123"), "0000000123")  # pandora+
        self.assertEqual(customer_order_key("pandora-10030052"), "dora-10030052")  # Yahoo!（SUBSTRING(注文番号,4,99)）
        self.assertEqual(customer_order_key("249-7891274-2867065"), "a-2867065")  # Amazon
        self.assertEqual(customer_order_key("2JaJ9j7BfvzsXXXXXXXXXX"), "order_2JaJ9j7Bfv")  # メルカリ

    def test_orders_already_in_base_system_are_excluded(self) -> None:
        # TW230 を通らずに作られた受注を流すと、SO9610 は TW230 しか見ないので二重受注になる。
        tw230 = FakeCursor([])
        base = FakeCursor([("0354723748", None), (None, "a-249-7891274-2867065"), ("x", "y")])

        class Both:
            def __init__(self) -> None:
                self.step = 0

            def execute(self, sql, *params):
                (tw230 if "TW230" in sql else base).execute(sql, *params)
                self.last = tw230 if "TW230" in sql else base

            def fetchall(self):
                return self.last.fetchall()

        states = read_states(Both(), ["210619-20261202-0354723748", "249-7891274-2867065", "pandora-1"], "2026-11-28")
        self.assertEqual(states, {"210619-20261202-0354723748": EXISTS, "249-7891274-2867065": EXISTS})
        self.assertTrue(EXISTING_ORDERS_SQL.strip().upper().startswith("SELECT"))
        new, done, _ = split_new([{"code": "210619-20261202-0354723748"}, {"code": "pandora-1"}], states)
        self.assertEqual([o["code"] for o in new], ["pandora-1"])

    def test_split(self) -> None:
        orders = [{"code": "a"}, {"code": "b"}, {"code": "c"}]
        new, done, pending = split_new(orders, {"a": DONE, "b": PENDING})
        self.assertEqual([o["code"] for o in new], ["c"])
        self.assertEqual([o["code"] for o in done], ["a"])
        self.assertEqual([o["code"] for o in pending], ["b"])


if __name__ == "__main__":
    unittest.main()
