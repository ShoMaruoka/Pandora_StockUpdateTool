"""メルカリShops API（GraphQL）の共通部。在庫更新と出荷通知で使う。

- 本番かサンドボックスかは settings.json の MERCARI_SHOPS_ENV で選ぶ。既定値は置かない（取り違えて本番へ送らないため）。
- User-Agent は「<契約時のクライアント名>/<ツールの版>」。クライアント名は認証ファイルの client_name。
- 一時的な失敗（5xx・INTERNAL_SERVER_ERROR・接続の失敗）は 2・5・10 秒待ってやり直す。
  メルカリはエラーを返しても処理を済ませていることがある（2026-12-09 サンドボックス）ので、
  やり直してよいのは、何度送っても同じ結果になる呼び出しだけである（在庫は絶対値、荷物の作成は同じ idempotencyKey）。
- 認証の失敗・ポイント超過・想定外のエラーは SystemExit（理由の文字列つき）。入力や状態で断られたときは ApiRejected。
- 例外とログに、アクセストークンを出さない。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from secrets_dir import SETTINGS_PATH, resolve_inventory_dir

VERSION = "1.0.0"
ENV_KEY = "MERCARI_SHOPS_ENV"
URLS = {
    "production": "https://api.mercari-shops.com/v1/graphql",
    "sandbox": "https://api.mercari-shops-sandbox.com/v1/graphql",
}
FILES = {
    "production": "mercari_shops.json",
    "sandbox": "mercari_shops_sandbox.json",
}
RETRY_WAITS = (2, 5, 10)
TIMEOUT_SECONDS = 60
# 入力や状態を理由に断られた。やり直さず、呼び出し元が SKU や荷物ごとに判断する。
REJECTED_CODES = frozenset({"NOT_FOUND", "BAD_USER_INPUT", "FAILED_PRECONDITION"})
RETRY_CODES = frozenset({"INTERNAL_SERVER_ERROR", "UNAVAILABLE", "DEADLINE_EXCEEDED"})
AUTH_CODES = frozenset({"UNAUTHENTICATED", "PERMISSION_DENIED", "FORBIDDEN"})
RATE_CODE = "TOO_MANY_REQUESTS"


class ApiRejected(Exception):
    """メルカリが入力や状態を理由に断った（NOT_FOUND・BAD_USER_INPUT・FAILED_PRECONDITION）。やり直さない。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code} {message}".strip())
        self.code = code
        self.message = message

    @property
    def reason(self) -> str:
        return f"{self.code} {self.message}".strip()


class _Retry(Exception):
    """一時的な失敗。待ってやり直す。"""


def load_client(settings_path=None) -> dict:
    """settings.json と認証ファイルから、接続先・トークン・クライアント名を読む。"""
    path = Path(SETTINGS_PATH if settings_path is None else settings_path)
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise SystemExit(f"settings.json を読めません: {path}")
    env = str(settings.get(ENV_KEY) or "").strip()
    if env not in URLS:
        raise SystemExit(f"settings.json の {ENV_KEY} に production か sandbox を書いてください。")
    token_path = resolve_inventory_dir(path) / FILES[env]
    try:
        store = json.loads(token_path.read_text(encoding="utf-8-sig"))
    except OSError:
        raise SystemExit(f"認証ファイルがありません: {token_path}")
    except ValueError:
        raise SystemExit(f"認証ファイルを読めません: {token_path}")
    token = str(store.get("access_token") or "").strip()
    name = str(store.get("client_name") or "").strip()
    if not token:
        raise SystemExit(f"認証ファイルの access_token が空です: {token_path}")
    if not name:
        raise SystemExit(f"認証ファイルの client_name が空です（契約時に付与されるクライアント名）: {token_path}")
    return {"env": env, "url": URLS[env], "access_token": token, "client_name": name}


def user_agent(client: dict) -> str:
    return f"{client['client_name']}/{VERSION}"


def call(client: dict, query: str, variables: dict | None = None, *, opener=urlopen, sleep=time.sleep, waits=RETRY_WAITS):
    """GraphQL を1回呼ぶ（一時的な失敗はやり直す）。(data, usage) を返す。usage は使ったポイントと残り。"""
    body = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    last = ""
    for attempt in range(len(waits) + 1):
        if attempt:
            print(f"retry {last}")
            sleep(waits[attempt - 1])
        request = Request(client["url"], data=body, method="POST")
        request.add_header("Authorization", "Bearer " + client["access_token"])
        request.add_header("User-Agent", user_agent(client))
        request.add_header("Content-Type", "application/json")
        try:
            return _once(client, request, opener)
        except _Retry as exc:
            last = _redact(str(exc), client)
    raise SystemExit(f"メルカリが一時的なエラーを返し続けたため止めました（{last}）")


def _once(client: dict, request: Request, opener):
    try:
        with opener(request, timeout=TIMEOUT_SECONDS) as response:
            status = int(getattr(response, "status", 200) or 200)
            headers = response.headers
            raw = response.read()
    except HTTPError as exc:
        status = exc.code
        headers = exc.headers or {}
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except (URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise _Retry(type(exc).__name__)
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else None
    except (ValueError, UnicodeDecodeError):
        payload = None
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if errors:
        _raise_for_errors(client, errors, status)
    if status in (401, 403, 404):
        raise SystemExit(f"メルカリの認証に失敗しました（HTTP {status}）。トークンと、登録した固定 IP を確かめてください。")
    if status == 429:
        raise SystemExit("メルカリの1時間のポイントを使い切りました（HTTP 429）。")
    if status >= 500:
        raise _Retry(f"HTTP {status}")
    if status != 200 or not isinstance(payload, dict) or "data" not in payload:
        if status == 200:
            raise _Retry("応答を読めませんでした")
        raise SystemExit(f"メルカリがエラーを返しました（HTTP {status}）")
    usage = {"cost": _header(headers, "X-RateLimit-Complexity"), "remaining": _header(headers, "X-Ratelimit-Remaining")}
    return payload["data"], usage


def _raise_for_errors(client: dict, errors: list, status: int) -> None:
    first = errors[0] if isinstance(errors[0], dict) else {}
    code = str((first.get("extensions") or {}).get("code") or "")
    message = _redact(str(first.get("message") or ""), client)[:200]
    if code in REJECTED_CODES:
        raise ApiRejected(code, message)
    if code in RETRY_CODES:
        raise _Retry(f"{code} {message}".strip())
    if code == RATE_CODE:
        raise SystemExit("メルカリの1時間のポイントを使い切りました（TOO_MANY_REQUESTS）。")
    if code in AUTH_CODES:
        raise SystemExit(f"メルカリの認証に失敗しました（{code}）。トークンと、登録した固定 IP を確かめてください。")
    if status >= 500 and not code:
        raise _Retry(f"HTTP {status}")
    raise SystemExit(f"メルカリがエラーを返しました（{code or 'HTTP ' + str(status)} {message}）".replace(" ）", "）"))


def _header(headers, name: str) -> str:
    try:
        value = headers.get(name)
    except AttributeError:
        value = None
    if value is None and isinstance(headers, dict):
        lowered = {str(key).lower(): val for key, val in headers.items()}
        value = lowered.get(name.lower())
    return "" if value is None else str(value)


def _redact(text: str, client: dict) -> str:
    token = str(client.get("access_token") or "")
    return text.replace(token, "***") if token else text
