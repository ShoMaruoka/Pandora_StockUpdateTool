"""ロジレスのトークンの期限監視。1 日 1 回、認可ファイルの有効期限だけを見て、危なければ Chatwork に知らせる。

    py -3 tools/logiless_token_check.py              見て、危なければ知らせる
    py -3 tools/logiless_token_check.py --dry-run    見るだけ（知らせない）

見るのはリフレッシュトークンの期限（30 日）。アクセストークンは 1 時間で切れるが（2026-12-21 から）、リフレッシュトークンが
生きていれば更新できるので見ない。夜間在庫更新と注残取込（15 分ごと）がアクセストークンを更新するたびに、リフレッシュトークンも
入れ替わって期限が 30 日後に延びる。更新が無くても残り 7 日で必ず更新する（logiless_api.REFRESH_TOKEN_BEFORE_SECONDS）ので、
残りが 5 日以下なら「自動更新が 2 日以上できていない」（更新の失敗が続いている・タスクが止まっている）として知らせる。
切れると認可のやり直しになる（夜間在庫更新_サーバー導入手順.md の手順 5）。

- ロジレスには接続しない。トークンの更新もしない（ここで更新すると、ほかのタスクが止まっていても気づけない）
- 正常なときは知らせない（ログにだけ書く）。危ない間は毎日知らせる
- 通知先は夜間在庫更新と同じ部屋（認証フォルダの chatwork.json。2026-12-10 決定）
- トークンの値は、ログにも通知にも出さない
- 終了コード: 0 正常 / 1 危ない・読めない・通知できない（タスク スケジューラの「前回の結果」でも分かる）
"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from logiless_api import refresh_deadline  # noqa: E402
from secrets_dir import app_root, config_path  # noqa: E402

DAY = 24 * 60 * 60
WARN_BEFORE_SECONDS = 5 * DAY  # 自動更新（残り 7 日）より 2 日あとまで待つ
STORE_PATH = config_path("logiless_oauth.json")
LOG_DIR = app_root() / "output" / "logiless_token" / "logs"
TITLE = "ロジレスのトークン"
REAUTHORIZE = "認可のやり直しが要ります（夜間在庫更新_サーバー導入手順.md の手順 5。開発者へ）。"


@dataclass
class Result:
    level: str  # ok / warn / expired / broken
    log: str
    notice: str | None = None


def read_store(path: Path) -> tuple[dict | None, str]:
    """認可ファイルを読む。読めなければ (None, 理由)。理由にファイルの中身は入れない。"""
    if not path.exists():
        return None, f"認可ファイルがありません: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"認可ファイルが読めません（{type(exc).__name__}）: {path}"
    if not isinstance(data, dict):
        return None, f"認可ファイルが読めません（形がちがう）: {path}"
    return data, ""


def check(store: dict | None, now: float, error: str = "") -> Result:
    if store is None:
        message = f"{TITLE}を確かめられません。{error}"
        return Result("broken", message, message + " 夜間在庫更新と注残取込も止まっている可能性があります。")
    try:
        expires_at = refresh_deadline(store)
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at <= 0:
        message = f"{TITLE}の有効期限が認可ファイルにありません。"
        return Result("broken", message, message + " 次の更新で直らなければ" + REAUTHORIZE)
    left = expires_at - now
    deadline = datetime.fromtimestamp(expires_at).strftime("%Y-%m-%d %H:%M")
    if left <= 0:
        message = f"{TITLE}の期限が切れています（期限 {deadline}）。"
        return Result("expired", message, message + " ロジレスの在庫・受注を読めません。" + REAUTHORIZE)
    remain = _remaining(left)
    if left <= WARN_BEFORE_SECONDS:
        message = f"{TITLE}の期限が近づいています。残り {remain}（期限 {deadline}）。"
        notice = (
            message
            + " ふだんは夜間在庫更新・注残取込が残り 7 日までに自動更新するので、2 日以上できていません。"
            + "両方のタスクが動いているか、ログに「トークンの更新に失敗しました」が出ていないかを見てください。"
            + "期限が切れると" + REAUTHORIZE
        )
        return Result("warn", message, notice)
    return Result("ok", f"{TITLE}: 残り {remain}（期限 {deadline}）。")


def _remaining(seconds: float) -> str:
    if seconds >= DAY:
        return f"{int(seconds // DAY)} 日"
    return f"{max(1, int(seconds // 3600))} 時間"


def run(*, store_path: Path, now: float, notify, log, dry_run: bool = False) -> int:
    """1 回分。notify(message) と log(text) は外から渡す（テストで差し替える）。"""
    store, error = read_store(store_path)
    result = check(store, now, error)
    log(f"{datetime.fromtimestamp(now):%Y-%m-%d %H:%M:%S} {result.level} {result.log}")
    if result.notice is None:
        return 0
    if dry_run:
        log("dry-run のため知らせません: " + result.notice)
        return 1
    try:
        notify(result.notice)
    except (Exception, SystemExit) as exc:
        reason = str(exc.code) if isinstance(exc, SystemExit) else type(exc).__name__
        log(f"通知に失敗しました: {reason}")
    return 1


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    unknown = [arg for arg in args if arg != "--dry-run"]
    if unknown:
        print("使い方: logiless_token_check [--dry-run]")
        return 1
    from notify_chatwork import load_config, post_chatwork

    log_path = LOG_DIR / f"logiless_token_{datetime.now():%Y%m}.log"

    def log(text: str) -> None:
        print(text)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            bom = "" if log_path.exists() else "﻿"  # メモ帳で文字化けしないよう、新しいファイルにだけ付ける
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(bom + text + "\n")
        except OSError:
            pass

    def notify(message: str) -> None:
        post_chatwork(load_config(), {"message": message, "csv": None, "filename": None})

    return run(store_path=STORE_PATH, now=time.time(), notify=notify, log=log, dry_run="--dry-run" in args)


if __name__ == "__main__":
    raise SystemExit(main())
