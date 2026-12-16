"""ロジレスのトークンの期限監視。ロジレス・Chatwork へは接続しない。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from logiless_token_check import WARN_BEFORE_SECONDS, check, read_store, run  # noqa: E402

NOW = datetime(2026, 12, 10, 8, 30).timestamp()
DAY = 24 * 60 * 60
SECRETS = {"access_token": "access-secret", "refresh_token": "refresh-secret", "client_id": "cid", "client_secret": "csecret"}


def store(expires_at) -> dict:
    return {**SECRETS, "expires_at": expires_at}


class CheckTest(unittest.TestCase):
    def test_far_from_expiry_is_ok(self) -> None:
        result = check(store(NOW + 20 * DAY), NOW)
        self.assertEqual(result.level, "ok")
        self.assertIsNone(result.notice)
        self.assertIn("残り 20 日", result.log)

    def test_one_hour_access_token_is_ok_while_refresh_token_is_valid(self) -> None:
        # アクセストークンは 1 時間で切れる（2026-12-21 から）。切れていても更新できるので知らせない
        for access in (NOW + 900, NOW - DAY):
            result = check({**store(access), "refresh_expires_at": NOW + 29 * DAY}, NOW)
            self.assertEqual(result.level, "ok")
            self.assertIn("残り 29 日", result.log)

    def test_warns_by_refresh_token_deadline(self) -> None:
        data = {**store(NOW - DAY), "refresh_expires_at": NOW + 2 * DAY}
        self.assertEqual(check(data, NOW).level, "warn")
        data["refresh_expires_at"] = NOW - 1
        self.assertEqual(check(data, NOW).level, "expired")

    def test_warn_threshold_is_after_auto_refresh_window(self) -> None:
        # ツールは残り 7 日で自動更新する。それより手前で知らせると毎月かならず鳴る
        self.assertLess(WARN_BEFORE_SECONDS, 7 * DAY)
        self.assertEqual(WARN_BEFORE_SECONDS, 5 * DAY)

    def test_six_days_left_is_still_ok(self) -> None:
        # 自動更新の 7 日を過ぎてもまだ 1 日は様子を見る（15 分ごとの回が更新するはず）
        self.assertEqual(check(store(NOW + 6 * DAY), NOW).level, "ok")

    def test_five_days_left_warns(self) -> None:
        result = check(store(NOW + WARN_BEFORE_SECONDS), NOW)
        self.assertEqual(result.level, "warn")
        self.assertIn("残り 5 日", result.notice)
        self.assertIn("2026-12-15 08:30", result.notice)  # 期限
        self.assertIn("自動更新", result.notice)

    def test_less_than_a_day_shows_hours(self) -> None:
        result = check(store(NOW + 3 * 60 * 60), NOW)
        self.assertEqual(result.level, "warn")
        self.assertIn("残り 3 時間", result.notice)

    def test_expired(self) -> None:
        result = check(store(NOW - 1), NOW)
        self.assertEqual(result.level, "expired")
        self.assertIn("切れています", result.notice)
        self.assertIn("認可", result.notice)

    def test_missing_or_broken_expiry(self) -> None:
        for value in (None, "", "abc", 0):
            data = {**SECRETS}
            if value is not None:
                data["expires_at"] = value
            result = check(data, NOW)
            self.assertEqual(result.level, "broken", value)
            self.assertIn("有効期限", result.notice)

    def test_unreadable_file(self) -> None:
        result = check(None, NOW, error="認可ファイルがありません")
        self.assertEqual(result.level, "broken")
        self.assertIn("認可ファイルがありません", result.notice)

    def test_no_secret_in_any_text(self) -> None:
        for expires in (NOW + 20 * DAY, NOW + DAY, NOW - DAY, "x"):
            result = check(store(expires), NOW)
            for text in (result.notice or "", result.log):
                for secret in SECRETS.values():
                    self.assertNotIn(secret, text)


class ReadStoreTest(unittest.TestCase):
    def test_reads_json(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "logiless_oauth.json"
            path.write_text(json.dumps(store(123)), encoding="utf-8")
            data, error = read_store(path)
        self.assertEqual(data["expires_at"], 123)
        self.assertEqual(error, "")

    def test_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            data, error = read_store(Path(folder) / "logiless_oauth.json")
        self.assertIsNone(data)
        self.assertIn("ありません", error)

    def test_broken_json_does_not_echo_content(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "logiless_oauth.json"
            path.write_text('{"refresh_token": "refresh-secret", ', encoding="utf-8")
            data, error = read_store(path)
        self.assertIsNone(data)
        self.assertIn("読めません", error)
        self.assertNotIn("refresh-secret", error)


class RunTest(unittest.TestCase):
    def go(self, data: dict | None, *, dry_run: bool = False, fail_notify: bool = False):
        sent: list[str] = []
        logs: list[str] = []

        def notify(message: str) -> None:
            if fail_notify:
                raise SystemExit("Chatwork へ接続できません")
            sent.append(message)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "logiless_oauth.json"
            if data is not None:
                path.write_text(json.dumps(data), encoding="utf-8")
            code = run(store_path=path, now=NOW, notify=notify, log=logs.append, dry_run=dry_run)
        return code, sent, logs

    def test_ok_sends_nothing(self) -> None:
        code, sent, logs = self.go(store(NOW + 20 * DAY))
        self.assertEqual(code, 0)
        self.assertEqual(sent, [])
        self.assertTrue(any("残り 20 日" in line for line in logs))

    def test_warn_sends_one_notice_and_exits_1(self) -> None:
        code, sent, _ = self.go(store(NOW + 2 * DAY))
        self.assertEqual(code, 1)  # タスク スケジューラの前回の結果でも分かるように
        self.assertEqual(len(sent), 1)
        self.assertIn("残り 2 日", sent[0])

    def test_missing_file_is_notified(self) -> None:
        code, sent, _ = self.go(None)
        self.assertEqual(code, 1)
        self.assertIn("ありません", sent[0])

    def test_dry_run_does_not_notify(self) -> None:
        code, sent, logs = self.go(store(NOW - DAY), dry_run=True)
        self.assertEqual(code, 1)
        self.assertEqual(sent, [])
        self.assertTrue(any("切れています" in line for line in logs))

    def test_notify_failure_is_logged(self) -> None:
        code, sent, logs = self.go(store(NOW - DAY), fail_notify=True)
        self.assertEqual(code, 1)
        self.assertTrue(any("通知に失敗しました" in line for line in logs))


if __name__ == "__main__":
    unittest.main()
