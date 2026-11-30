"""ロジレスのフリー在庫。0件も辞書に残し、APIへは接続しない。"""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from logiless_stock import (  # noqa: E402
    REFRESH_BEFORE_SECONDS,
    fetch_free_stock,
    items_to_stock,
    needs_refresh,
    redact,
)

NOW = 1_800_000_000
DAY = 24 * 60 * 60


def article(code: str, free: int) -> dict:
    return {"article": {"code": code, "name": "sample"}, "free": free}


class LogilessStockTest(unittest.TestCase):
    def test_zero_free_stock_is_kept(self) -> None:
        stock = items_to_stock([article("307679", 0), article("263860", 4)], 2)
        self.assertEqual(stock, {"307679": 0, "263860": 4})

    def test_duplicate_code_fails(self) -> None:
        with self.assertRaises(ValueError):
            items_to_stock([article("307679", 1), article("307679", 0)], 2)

    def test_count_mismatch_fails(self) -> None:
        with self.assertRaises(ValueError):
            items_to_stock([article("307679", 0)], 2)

    def test_token_is_removed_from_messages(self) -> None:
        store = {"access_token": "access-secret", "refresh_token": "refresh-secret", "client_secret": "client-secret"}
        hidden = redact("Bearer access-secret refresh-secret client-secret", store)
        self.assertNotIn("access-secret", hidden)
        self.assertNotIn("refresh-secret", hidden)
        self.assertNotIn("client-secret", hidden)

    def test_unauthorized_refreshes_once_and_includes_zero(self) -> None:
        calls = {"count": 0}

        def api_get(store: dict, path: str) -> dict:
            calls["count"] += 1
            if calls["count"] == 1:
                raise HTTPError("https://example.test", 401, "unauthorized", {}, io.BytesIO(b""))
            self.assertIn("min_free=0", path)
            self.assertEqual(store["access_token"], "new-access")
            return {"total_count": 1, "data": [article("307679", 0)]}

        def refresh(store: dict) -> None:
            store["access_token"] = "new-access"

        store = {"access_token": "old-access", "expires_at": NOW + 20 * DAY}
        stock = fetch_free_stock(store, api_get, refresh, now=NOW)
        self.assertEqual(stock, {"307679": 0})
        self.assertEqual(calls["count"], 2)

    def run_with_expiry(self, store: dict) -> list[str]:
        """期限を変えて1ページ取り、refresh と api_get の呼ばれた順を返す。"""
        events: list[str] = []

        def api_get(store: dict, path: str) -> dict:
            events.append("get:" + store["access_token"])
            return {"total_count": 1, "data": [article("307679", 3)]}

        def refresh(store: dict) -> None:
            events.append("refresh")
            store["access_token"] = "new-access"

        fetch_free_stock(store, api_get, refresh, now=NOW)
        return events

    def test_refreshes_before_request_when_expiry_is_near(self) -> None:
        # ロジレスはアクセストークンもリフレッシュトークンも30日で切れる。
        # 401 を待つとリフレッシュトークンも切れているので、期限前に更新する。
        events = self.run_with_expiry({"access_token": "old-access", "expires_at": NOW + 6 * DAY})
        self.assertEqual(events, ["refresh", "get:new-access"])

    def test_refreshes_when_already_expired(self) -> None:
        events = self.run_with_expiry({"access_token": "old-access", "expires_at": NOW - DAY})
        self.assertEqual(events, ["refresh", "get:new-access"])

    def test_refreshes_when_expiry_is_unknown(self) -> None:
        events = self.run_with_expiry({"access_token": "old-access"})
        self.assertEqual(events, ["refresh", "get:new-access"])

    def test_does_not_refresh_when_expiry_is_far(self) -> None:
        events = self.run_with_expiry({"access_token": "old-access", "expires_at": NOW + 8 * DAY})
        self.assertEqual(events, ["get:old-access"])

    def test_needs_refresh_boundary(self) -> None:
        self.assertTrue(needs_refresh({"expires_at": NOW + REFRESH_BEFORE_SECONDS}, NOW))
        self.assertFalse(needs_refresh({"expires_at": NOW + REFRESH_BEFORE_SECONDS + 1}, NOW))

    def test_existing_export_still_uses_min_free_one(self) -> None:
        source = (ROOT / "testtools" / "logiless_export_stock.py").read_text(encoding="utf-8")
        self.assertIn('"min_free": 1', source)


if __name__ == "__main__":
    unittest.main()
