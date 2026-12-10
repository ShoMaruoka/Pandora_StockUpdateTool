"""卸在庫チェックの配信 JSON と Chatwork の文面。一時フォルダに書いて確かめる。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from alert_publish import build_payload, failure_message, publish_failure, publish_success, read_status, success_message  # noqa: E402
from alert_rules import add_order_status, evaluate, stock_item  # noqa: E402

COUNTS = {
    "stockout": 5, "urgent": 10, "warehouse": 37, "alerts": 52, "unmatched": 30, "unknown_stock": 2,
    "order_needed": 12, "overdue": 1, "awaiting": 8, "check": 0, "within": 31,
}


def result(day: str = "2026-12-09") -> dict:
    stock = {
        "100001": stock_item(code="100001", jan="J1", name="欠品", spec="", supplier="仕入先", g=0, h=0, i=0, j=0),
        "100002": stock_item(code="100002", jan="J2", name="不明", spec="", supplier="仕入先", g=None, h=1, i=0, j=0),
    }
    orders = [{"sku": s, "name": "商品", "date": f"2026-12-0{d}", "q": 1} for s in ("100001", "100002", "999999") for d in range(2, 9)]
    r = evaluate(stock, orders, end="2026-12-08", days=7, target=7, share=50, stock_date=day, history=[], min_date="2026-12-02", max_date="2026-12-08", today=day)
    add_order_status(r, {"100001": {"qty": {"g": 3}, "due": {"g": "2026-12-12"}}}, day)
    return r


def payload(day: str = "2026-12-09") -> dict:
    return build_payload(
        result(day), params={"days": 7, "target": 7, "share": 50, "urgent": 5}, counts=COUNTS, stock_count=2,
        run_at=day + "T07:30:00+09:00", finished_at=day + "T07:31:05+09:00",
    )


class PayloadTest(unittest.TestCase):
    def test_contents(self) -> None:
        p = payload()
        self.assertEqual((p["stockDate"], p["start"], p["end"], p["ruleVersion"], p["params"]["days"]), ("2026-12-09", "2026-12-02", "2026-12-08", "1", 7))
        (row,) = p["alerts"]
        self.assertEqual(
            (row["code"], row["status"], row["orderStatus"], row["backlog"], row["dueDate"], row["shortAfter"]),
            ("100001", "欠品", "追加発注", 3, "2026-12-12", 4),
        )
        self.assertEqual([g["code"] for g in p["invalid"]], ["100002"])
        self.assertEqual(p["unknown"], [{"sku": "999999", "name": "商品", "qty": 7, "reason": "定番在庫に該当WebCDなし"}])
        self.assertIn("在庫データに空欄・不正な数量がある 1 商品", p["warnings"][0])
        json.dumps(p, allow_nan=False)  # Infinity・NaN が残っていない

    def test_no_secrets(self) -> None:
        text = json.dumps(payload(), ensure_ascii=False)
        for word in ("password", "PWD", "token", "refresh", "Server="):
            self.assertNotIn(word, text)


class PublishTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.web = Path(self.tmp.name) / "web"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def read(self, name: str):
        return json.loads((self.web / "data" / name).read_text(encoding="utf-8"))

    def test_success_then_failure_keeps_latest(self) -> None:
        publish_success(self.web, payload(), "2026-12-09")
        before = (self.web / "data" / "latest.json").read_bytes()
        status = publish_failure(self.web, run_at="2026-12-10T07:30:00+09:00", finished_at="2026-12-10T07:31:00+09:00", error="Amazon がエラーを返しました")
        self.assertEqual((self.web / "data" / "latest.json").read_bytes(), before)
        self.assertEqual(self.read("status.json"), status)
        self.assertEqual((status["state"], status["lastSuccess"]["stockDate"]), ("失敗", "2026-12-09"))
        self.assertEqual(self.read("results/index.json"), {"dates": ["2026-12-09"]})
        self.assertEqual(list((self.web / "data").rglob("*.tmp")), [])

    def test_old_results_are_removed(self) -> None:
        for day in ("2026-11-24", "2026-11-25", "2026-12-08"):
            publish_success(self.web, payload(day), day)
        publish_success(self.web, payload("2026-12-09"), "2026-12-09")
        self.assertEqual(self.read("results/index.json"), {"dates": ["2026-12-09", "2026-12-08", "2026-11-25"]})
        self.assertFalse((self.web / "data" / "results" / "2026-11-24.json").exists())
        self.assertEqual(self.read("latest.json")["stockDate"], "2026-12-09")

    def test_failure_without_any_success(self) -> None:
        self.assertEqual(read_status(self.web), {})
        status = publish_failure(self.web, run_at="a", finished_at="b", error="x")
        self.assertIsNone(status["lastSuccess"])


class MessageTest(unittest.TestCase):
    def test_success_message_puts_action_counts_first(self) -> None:
        self.assertEqual(
            success_message(payload(), "http://srv:8081/"),
            "卸在庫チェック 12/9: 要発注・追加発注 12／納期超過 1／入荷待ち 8（欠品 5／緊急 10／倉庫別のみ 37／在庫要確認 2／未照合 30）\nhttp://srv:8081/",
        )

    def test_failure_message(self) -> None:
        self.assertEqual(
            failure_message("Amazon がエラーを返しました (403)", {"stockDate": "2026-12-08", "finishedAt": "2026-12-08T07:31:05+09:00"}, ""),
            "卸在庫チェック: 今朝の算出に失敗しました。画面は最後に成功した 12/8（07:31）の結果のままです。\n理由: Amazon がエラーを返しました (403)",
        )
        self.assertIn("最後に成功した なしの結果", failure_message("x", None, ""))


if __name__ == "__main__":
    unittest.main()
