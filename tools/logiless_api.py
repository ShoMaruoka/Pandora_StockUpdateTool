"""ロジレス API の共通部。認可ファイルの読み書き、トークン更新、GET、秘密情報の伏せ字。

在庫（logiless_stock.py）と受注（注残取込）で共用する。認可ファイルは1つ（logiless_oauth.json）。
"""
from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from secrets_dir import config_path

TOKEN_URL = "https://app2.logiless.com/oauth2/token"
API_BASE = "https://app2.logiless.com/api/v1/merchant"
STORE_PATH = config_path("logiless_oauth.json")
LOCK_PATH = STORE_PATH.with_name("logiless_oauth.lock")
LOCK_TIMEOUT_SECONDS = 120
# アクセストークンは 1 時間（2026-12-21 13:00 より前に発行された分は 30 日）、リフレッシュトークンは 30 日で切れる。
# どちらかの残りが次の秒数以下なら、API を呼ぶ前に更新する。リフレッシュトークンの方を見ないと、両方が同時に
# 切れる 30 日のアクセストークンで、更新の機会を逃して認可のやり直しになる。
REFRESH_BEFORE_SECONDS = 5 * 60
REFRESH_TOKEN_BEFORE_SECONDS = 7 * 24 * 60 * 60
REFRESH_TOKEN_SECONDS = 30 * 24 * 60 * 60  # 応答に期限が無いので、発行からの日数で数える


def redact(message: str, store: dict) -> str:
    hidden = message
    values = [str(store.get(key) or "") for key in ("access_token", "refresh_token", "client_secret", "client_id")]
    for value in sorted(values, key=len, reverse=True):
        if value:
            hidden = hidden.replace(value, "***")
    return hidden


def refresh_deadline(store: dict) -> int:
    """リフレッシュトークンの期限。不明なら 0。

    前の版が書いた認可ファイルには refresh_expires_at が無い。そのときは 2 つのトークンの期限が同じ（30 日）とみなす。
    """
    return int(store.get("refresh_expires_at") or store.get("expires_at") or 0)


def needs_refresh(store: dict, now: float) -> bool:
    """どちらかのトークンの期限が近い、切れている、または不明なら True。"""
    expires_at = int(store.get("expires_at") or 0)
    return expires_at - now <= REFRESH_BEFORE_SECONDS or refresh_deadline(store) - now <= REFRESH_TOKEN_BEFORE_SECONDS


def apply_token(store: dict, token: dict, now: float) -> None:
    """トークン更新の応答を store に入れる。リフレッシュトークンが入れ替わらなければ、その期限は延ばさない。"""
    deadline = refresh_deadline(store)
    store["access_token"] = token.get("access_token") or ""
    if token.get("refresh_token"):
        store["refresh_token"] = token["refresh_token"]
        deadline = int(now) + REFRESH_TOKEN_SECONDS
    store["token_type"] = token.get("token_type") or store.get("token_type") or ""
    store["expires_at"] = int(now) + int(token.get("expires_in") or 0)
    store["refresh_expires_at"] = deadline


def refresh_if_needed(store: dict, refresh, now: float | None = None) -> None:
    if needs_refresh(store, time.time() if now is None else now):
        refresh(store)


def get_with_retry(store: dict, path: str, api_get, refresh, action: str) -> dict:
    """GET する。401 なら1回だけトークンを更新してやり直す。失敗は「{action}に失敗しました」で止める。"""
    try:
        return api_get(store, path)
    except HTTPError as exc:
        if exc.code != 401:
            detail = redact(exc.read().decode("utf-8", errors="replace"), store)
            raise SystemExit(f"{action}に失敗しました ({exc.code}): {detail}") from exc
        refresh(store)
        try:
            return api_get(store, path)
        except HTTPError as retry_exc:
            detail = redact(retry_exc.read().decode("utf-8", errors="replace"), store)
            raise SystemExit(f"{action}に失敗しました ({retry_exc.code}): {detail}") from retry_exc


def load_store() -> dict:
    if not STORE_PATH.exists():
        raise SystemExit(f"認可ファイルがありません: {STORE_PATH}")
    return json.loads(STORE_PATH.read_text(encoding="utf-8"))


@contextmanager
def file_lock(path: Path, timeout: float = LOCK_TIMEOUT_SECONDS, wait: float = 0.5):
    """別プロセスと同時に入らないためのロック。timeout 秒待っても取れなければ止める。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    deadline = time.monotonic() + timeout
    try:
        while not _try_lock(handle):
            if time.monotonic() >= deadline:
                raise SystemExit(f"ロックを取れませんでした: {path}")
            time.sleep(wait)
        try:
            yield
        finally:
            _unlock(handle)
    finally:
        handle.close()


def refresh_with_lock(store: dict, read_disk, do_refresh, lock) -> None:
    """ロックの中で認可ファイルを読み直し、別プロセスが更新済みならそれを使う。まだなら更新する。

    ロジレスはリフレッシュでリフレッシュトークンも入れ替わる。夜間在庫更新と注残取込が
    同時に古いリフレッシュトークンで更新すると片方が invalid_grant になるので、これを防ぐ。
    """
    with lock():
        disk = read_disk()
        if disk.get("access_token") and disk.get("access_token") != store.get("access_token"):
            store.update(disk)
            return
        do_refresh(store)


def refresh_access_token(store: dict) -> None:
    refresh_with_lock(store, load_store, _refresh_now, lambda: file_lock(LOCK_PATH))


def _refresh_now(store: dict) -> None:
    body = urlencode(
        {
            "client_id": store["client_id"],
            "client_secret": store["client_secret"],
            "refresh_token": store["refresh_token"],
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    request = Request(
        TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            token = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = redact(exc.read().decode("utf-8", errors="replace"), store)
        raise SystemExit(f"トークンの更新に失敗しました ({exc.code}): {detail}") from exc
    apply_token(store, token, time.time())
    if not store["access_token"]:
        raise SystemExit("更新後のアクセストークンがありません。")
    save_store_atomic(STORE_PATH, store)


def save_store_atomic(path: Path, store: dict) -> None:
    """一時ファイルに書いてから置き換える。サーバーは毎日 0:10 に再起動するので、書いている途中で
    止まって認可ファイルが壊れると、入れ替わったリフレッシュトークンを失い、認可をやり直すことになる。"""
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(store, ensure_ascii=False, indent=2))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def _try_lock(handle) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(handle) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def api_get(store: dict, path: str) -> dict:
    url = f"{API_BASE}/{store['merchant_id']}{path}"
    request = Request(url, headers={"Authorization": "Bearer " + store["access_token"]})
    try:
        with urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError:
        raise
    except URLError as exc:
        raise SystemExit("ロジレスへ接続できません: " + redact(str(exc.reason), store)) from exc
