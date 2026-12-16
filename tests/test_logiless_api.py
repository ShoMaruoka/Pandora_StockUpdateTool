"""ロジレス API の共通部。APIへは接続しない。"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from logiless_api import (  # noqa: E402
    REFRESH_BEFORE_SECONDS,
    REFRESH_TOKEN_BEFORE_SECONDS,
    REFRESH_TOKEN_SECONDS,
    apply_token,
    file_lock,
    get_with_retry,
    refresh_with_lock,
    needs_refresh,
    redact,
    refresh_if_needed,
    save_store_atomic,
)

NOW = 1_800_000_000
HOUR = 60 * 60
DAY = 24 * HOUR


def tokens(access_left: int, refresh_left: int = 20 * DAY) -> dict:
    return {"expires_at": NOW + access_left, "refresh_expires_at": NOW + refresh_left}


def http_error(code: int, body: bytes = b"") -> HTTPError:
    return HTTPError("https://example.test", code, "error", {}, io.BytesIO(body))


class LogilessApiTest(unittest.TestCase):
    def test_token_is_removed_from_messages(self) -> None:
        store = {"access_token": "access-secret", "refresh_token": "refresh-secret", "client_secret": "client-secret"}
        hidden = redact("Bearer access-secret refresh-secret client-secret", store)
        self.assertNotIn("access-secret", hidden)
        self.assertNotIn("refresh-secret", hidden)
        self.assertNotIn("client-secret", hidden)

    def test_needs_refresh_boundary(self) -> None:
        self.assertTrue(needs_refresh(tokens(REFRESH_BEFORE_SECONDS), NOW))
        self.assertFalse(needs_refresh(tokens(REFRESH_BEFORE_SECONDS + 1), NOW))

    def test_one_hour_token_is_reused_by_next_15_minute_run(self) -> None:
        # アクセストークンは 1 時間（2026-12-21 から）。15 分ごとの回が毎回更新しないこと
        self.assertFalse(needs_refresh(tokens(HOUR), NOW))
        self.assertFalse(needs_refresh(tokens(HOUR), NOW + 45 * 60))
        self.assertTrue(needs_refresh(tokens(HOUR), NOW + 60 * 60))

    def test_refreshes_when_refresh_token_is_near_expiry(self) -> None:
        self.assertTrue(needs_refresh(tokens(HOUR, REFRESH_TOKEN_BEFORE_SECONDS), NOW))
        self.assertFalse(needs_refresh(tokens(HOUR, REFRESH_TOKEN_BEFORE_SECONDS + 1), NOW))

    def test_old_30_day_token_is_refreshed_7_days_before(self) -> None:
        # リフレッシュトークンの期限が無い前の版の認可ファイル。両方が同時に切れるので、直前まで待たない
        self.assertTrue(needs_refresh({"expires_at": NOW + 7 * DAY}, NOW))
        self.assertFalse(needs_refresh({"expires_at": NOW + 8 * DAY}, NOW))

    def test_unknown_expiry_is_refreshed(self) -> None:
        self.assertTrue(needs_refresh({}, NOW))

    def test_apply_token_records_both_deadlines(self) -> None:
        store = {"access_token": "a1", "refresh_token": "r1", "refresh_expires_at": 1}
        apply_token(store, {"access_token": "a2", "refresh_token": "r2", "expires_in": 3600}, NOW)
        self.assertEqual((store["access_token"], store["refresh_token"]), ("a2", "r2"))
        self.assertEqual(store["expires_at"], NOW + HOUR)
        self.assertEqual(store["refresh_expires_at"], NOW + REFRESH_TOKEN_SECONDS)

    def test_apply_token_keeps_deadline_when_refresh_token_is_not_replaced(self) -> None:
        store = {"refresh_token": "r1", "expires_at": NOW + DAY}
        apply_token(store, {"access_token": "a2", "expires_in": 3600}, NOW)
        self.assertEqual(store["refresh_token"], "r1")
        self.assertEqual(store["refresh_expires_at"], NOW + DAY)  # 前の版のファイルから引き継ぐ

    def test_refresh_if_needed_calls_refresh_only_when_near(self) -> None:
        calls: list[str] = []
        refresh_if_needed(tokens(REFRESH_BEFORE_SECONDS + 1), lambda s: calls.append("far"), NOW)
        refresh_if_needed(tokens(REFRESH_BEFORE_SECONDS), lambda s: calls.append("near"), NOW)
        self.assertEqual(calls, ["near"])

    def test_unauthorized_refreshes_once_and_retries(self) -> None:
        events: list[str] = []

        def api_get(store: dict, path: str) -> dict:
            events.append("get:" + store["access_token"])
            if store["access_token"] == "old":
                raise http_error(401)
            return {"ok": True}

        def refresh(store: dict) -> None:
            events.append("refresh")
            store["access_token"] = "new"

        body = get_with_retry({"access_token": "old"}, "/x", api_get, refresh, "受注取得")
        self.assertEqual(body, {"ok": True})
        self.assertEqual(events, ["get:old", "refresh", "get:new"])

    def test_other_error_does_not_refresh_and_hides_secret(self) -> None:
        refreshed: list[bool] = []

        def api_get(store: dict, path: str) -> dict:
            raise http_error(403, b"denied for secret-token")

        with self.assertRaises(SystemExit) as caught:
            get_with_retry({"access_token": "secret-token"}, "/x", api_get, lambda s: refreshed.append(True), "受注取得")
        message = str(caught.exception)
        self.assertIn("受注取得に失敗しました (403)", message)
        self.assertNotIn("secret-token", message)
        self.assertEqual(refreshed, [])

    def test_second_unauthorized_stops(self) -> None:
        def api_get(store: dict, path: str) -> dict:
            raise http_error(401)

        with self.assertRaises(SystemExit) as caught:
            get_with_retry({"access_token": "a"}, "/x", api_get, lambda s: None, "在庫取得")
        self.assertIn("在庫取得に失敗しました (401)", str(caught.exception))


class RefreshLockTest(unittest.TestCase):
    def run_refresh(self, store: dict, disk: dict) -> list[str]:
        events: list[str] = []

        @contextmanager
        def lock():
            events.append("lock")
            yield
            events.append("unlock")

        def do_refresh(target: dict) -> None:
            events.append("refresh")
            target["access_token"] = "fresh"

        refresh_with_lock(store, lambda: dict(disk), do_refresh, lock)
        return events

    def test_refreshes_inside_lock_when_disk_is_same(self) -> None:
        store = {"access_token": "old", "refresh_token": "r1"}
        events = self.run_refresh(store, {"access_token": "old", "refresh_token": "r1"})
        self.assertEqual(events, ["lock", "refresh", "unlock"])
        self.assertEqual(store["access_token"], "fresh")

    def test_uses_token_another_process_already_refreshed(self) -> None:
        # 夜間在庫更新が先に更新していたら、古いリフレッシュトークンで更新し直さない。
        store = {"access_token": "old", "refresh_token": "r1", "expires_at": 1}
        events = self.run_refresh(store, {"access_token": "new", "refresh_token": "r2", "expires_at": 99})
        self.assertEqual(events, ["lock", "unlock"])
        self.assertEqual(store, {"access_token": "new", "refresh_token": "r2", "expires_at": 99})

    def test_file_lock_excludes_second_holder(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "x.lock"
            with file_lock(path):
                with self.assertRaises(SystemExit):
                    with _other_handle_lock(path):
                        pass
            with file_lock(path, timeout=0):
                pass

    def test_store_is_replaced_whole_and_leaves_no_temp(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "logiless_oauth.json"
            path.write_text('{"refresh_token": "old"}', encoding="utf-8")
            save_store_atomic(path, {"refresh_token": "新"})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"refresh_token": "新"})
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["logiless_oauth.json"])


@contextmanager
def _other_handle_lock(path: Path):
    """同じファイルを別のハンドルで取りにいく（別プロセスの代わり）。"""
    with file_lock(path, timeout=0.2, wait=0.05):
        yield


if __name__ == "__main__":
    unittest.main()
