"""メルカリShops API の共通部。HTTP は偽物で、外部には接続しない。"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import mercari_shops  # noqa: E402
from mercari_shops import ApiRejected, call, load_client, user_agent  # noqa: E402

TOKEN = "secret-token-123"


def client() -> dict:
    return {"env": "sandbox", "url": mercari_shops.URLS["sandbox"], "access_token": TOKEN, "client_name": "PANDORA"}


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def http_error(code, body=b"", headers=None):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return HTTPError("https://example.invalid", code, "error", headers or {}, io.BytesIO(data))


class Opener:
    """順に応答を返す。例外ならそれを投げる。受け取ったリクエストを残す。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def gql_error(code, message="x"):
    return {"errors": [{"message": message, "extensions": {"code": code}}]}


def run(opener, waits=(2, 5, 10)):
    slept = []
    result = call(client(), "{ products(first:1){ pageInfo{ hasNextPage } } }", {"a": 1}, opener=opener, sleep=slept.append, waits=waits)
    return result, slept


class LoadClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.dir = Path(self.folder.name)
        self.settings = self.dir / "settings.json"

    def tearDown(self) -> None:
        self.folder.cleanup()

    def write_settings(self, **values) -> None:
        self.settings.write_text(json.dumps({"EC_INVENTORY_DIR": str(self.dir), **values}), encoding="utf-8")

    def write_token(self, name, **values) -> None:
        # 人が作るファイルなので、BOM 付きでも読める。
        (self.dir / name).write_text(json.dumps(values), encoding="utf-8-sig")

    def test_sandbox(self) -> None:
        self.write_settings(MERCARI_SHOPS_ENV="sandbox")
        self.write_token("mercari_shops_sandbox.json", access_token=TOKEN, client_name="PANDORA")
        found = load_client(self.settings)
        self.assertEqual(found["url"], "https://api.mercari-shops-sandbox.com/v1/graphql")
        self.assertEqual(found["access_token"], TOKEN)
        self.assertEqual(found["env"], "sandbox")

    def test_production(self) -> None:
        self.write_settings(MERCARI_SHOPS_ENV="production")
        self.write_token("mercari_shops.json", access_token=TOKEN, client_name="PANDORA")
        self.assertEqual(load_client(self.settings)["url"], "https://api.mercari-shops.com/v1/graphql")

    def test_missing_or_wrong_env_fails(self) -> None:
        self.write_token("mercari_shops.json", access_token=TOKEN, client_name="PANDORA")
        for values in ({}, {"MERCARI_SHOPS_ENV": ""}, {"MERCARI_SHOPS_ENV": "prod"}):
            self.write_settings(**values)
            with self.assertRaises(SystemExit, msg=str(values)):
                load_client(self.settings)

    def test_missing_settings_file_fails(self) -> None:
        with self.assertRaises(SystemExit):
            load_client(self.dir / "none.json")

    def test_missing_token_file_fails(self) -> None:
        self.write_settings(MERCARI_SHOPS_ENV="production")
        with self.assertRaises(SystemExit) as caught:
            load_client(self.settings)
        self.assertIn("mercari_shops.json", str(caught.exception.code))

    def test_empty_token_or_client_name_fails(self) -> None:
        self.write_settings(MERCARI_SHOPS_ENV="sandbox")
        for values in ({"access_token": "", "client_name": "PANDORA"}, {"access_token": TOKEN, "client_name": " "}):
            self.write_token("mercari_shops_sandbox.json", **values)
            with self.assertRaises(SystemExit) as caught:
                load_client(self.settings)
            self.assertNotIn(TOKEN, str(caught.exception.code))


class CallTest(unittest.TestCase):
    def test_sends_headers_and_body(self) -> None:
        opener = Opener(FakeResponse(200, {"data": {"ok": 1}}, {"X-RateLimit-Complexity": "3", "X-Ratelimit-Remaining": "9990"}))
        (data, usage), slept = run(opener)
        self.assertEqual(data, {"ok": 1})
        self.assertEqual(usage, {"cost": "3", "remaining": "9990"})
        self.assertEqual(slept, [])
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://api.mercari-shops-sandbox.com/v1/graphql")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + TOKEN)
        self.assertEqual(request.get_header("User-agent"), user_agent(client()))
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), {"query": "{ products(first:1){ pageInfo{ hasNextPage } } }", "variables": {"a": 1}})

    def test_user_agent_is_client_name_and_version(self) -> None:
        self.assertEqual(user_agent(client()), f"PANDORA/{mercari_shops.VERSION}")

    def test_retries_5xx_and_internal_error(self) -> None:
        opener = Opener(
            http_error(503, b"upstream connect error"),
            FakeResponse(200, gql_error("INTERNAL_SERVER_ERROR", "temporarily unavailable")),
            URLError("timed out"),
            FakeResponse(200, {"data": {"ok": 1}}),
        )
        (data, _usage), slept = run(opener)
        self.assertEqual(data, {"ok": 1})
        self.assertEqual(slept, [2, 5, 10])

    def test_timeout_is_retried(self) -> None:
        opener = Opener(TimeoutError("read timed out"), FakeResponse(200, {"data": {"ok": 1}}))
        (data, _usage), slept = run(opener)
        self.assertEqual(slept, [2])

    def test_gives_up_after_three_retries(self) -> None:
        opener = Opener(*(http_error(503) for _ in range(4)))
        with self.assertRaises(SystemExit) as caught:
            run(opener)
        self.assertEqual(len(opener.requests), 4)
        self.assertIn("一時的", str(caught.exception.code))

    def test_auth_errors_are_not_retried(self) -> None:
        for code in (401, 403, 404):
            opener = Opener(http_error(code, b"not found"))
            with self.assertRaises(SystemExit, msg=str(code)) as caught:
                run(opener)
            self.assertEqual(len(opener.requests), 1)
            self.assertIn(str(code), str(caught.exception.code))

    def test_unauthenticated_code_is_not_retried(self) -> None:
        for code in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
            opener = Opener(FakeResponse(200, gql_error(code)))
            with self.assertRaises(SystemExit):
                run(opener)
            self.assertEqual(len(opener.requests), 1)

    def test_rate_limit_fails_without_waiting(self) -> None:
        for response in (http_error(400, gql_error("TOO_MANY_REQUESTS")), http_error(429, b"")):
            opener = Opener(response)
            with self.assertRaises(SystemExit) as caught:
                run(opener)
            self.assertEqual(len(opener.requests), 1)
            self.assertIn("ポイント", str(caught.exception.code))

    def test_rejections_are_returned_to_caller(self) -> None:
        for code, response in (
            ("NOT_FOUND", FakeResponse(200, gql_error("NOT_FOUND", "product variant not found"))),
            ("BAD_USER_INPUT", http_error(400, gql_error("BAD_USER_INPUT", "invalid value"))),
            ("FAILED_PRECONDITION", FakeResponse(200, gql_error("FAILED_PRECONDITION"))),
            ("BAD_USER_INPUT", http_error(500, gql_error("BAD_USER_INPUT", "Query complexity is 2001"))),
        ):
            opener = Opener(response)
            with self.assertRaises(ApiRejected) as caught:
                run(opener)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(len(opener.requests), 1)

    def test_unknown_error_code_fails(self) -> None:
        opener = Opener(FakeResponse(200, gql_error("SOMETHING_NEW")))
        with self.assertRaises(SystemExit) as caught:
            run(opener)
        self.assertIn("SOMETHING_NEW", str(caught.exception.code))

    def test_token_never_appears_in_errors(self) -> None:
        responses = (
            FakeResponse(200, gql_error("SOMETHING_NEW", f"bad token {TOKEN}")),
            http_error(401, f"token {TOKEN}".encode()),
            FakeResponse(200, gql_error("NOT_FOUND", f"x {TOKEN}")),
        )
        for response in responses:
            opener = Opener(response)
            try:
                run(opener)
            except ApiRejected as exc:
                self.assertNotIn(TOKEN, str(exc))
                self.assertNotIn(TOKEN, exc.reason)
            except SystemExit as exc:
                self.assertNotIn(TOKEN, str(exc.code))

    def test_broken_json_on_200_is_retried(self) -> None:
        opener = Opener(FakeResponse(200, b"<html>"), FakeResponse(200, {"data": {"ok": 1}}))
        (data, _usage), slept = run(opener)
        self.assertEqual(data, {"ok": 1})
        self.assertEqual(slept, [2])


if __name__ == "__main__":
    unittest.main()
