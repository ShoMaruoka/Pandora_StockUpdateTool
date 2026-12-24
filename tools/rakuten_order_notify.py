"""楽天・Yahoo 注文更新の Chatwork 通知を組み立てる。Chatwork へは接続しない（送るのは notify_chatwork.post_chatwork）。

仕様: docs/楽天注文更新_仕様.md「通知」、実装計画 Task 6
- 毎回: 更新した注文（処理ごとの件数と CSV）、エラーにした注文、送った後の変更・古い受注、止まった
  （エラー・変更・古い受注は本体が記録で一度だけに絞って渡す）
- 1 日 1 回: 【未】にした注文（人が直す分）は DAILY_HOUR 以降の最初の回、licenseKey の期限と Yahoo の認可の注意はその日の最初の回
- どれにも当たらない回は送らない
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from ship_notify import _csv, _text

TITLE = "[楽天注文更新]"
DAILY_HOUR = 18
EXPIRY_WARN_DAYS = 14

STEP_LABELS = {
    "memo": "注残警告のメモ",  # No.51
    "info": "② 受注情報反映",
    "thanks": "④ サンクス【未】の振り分け",
    "direct": "⑤ 直送の振り分け",  # No.67
    "ship": "① 運送便番号反映",
    "notes": "Yahoo の社内メモ",  # No.67
}
STEP_ORDER = ("memo", "info", "thanks", "direct", "ship", "notes")

UPDATED_COLUMNS = ["処理", "注文番号", "客先注文番号", "内容"]
ERROR_COLUMNS = ["処理", "注文番号", "客先注文番号", "理由"]
TODO_COLUMNS = ["注文番号", "客先注文番号", "理由"]
CHANGED_COLUMNS = ["注文番号", "客先注文番号", "理由", "詳細"]

KEY_TODO = "todo"
KEY_EXPIRY = "expiry"
KEY_AUTH = "auth"


@dataclass
class StoreResult:
    """1 店舗の 1 回分の結果。行は上の列名の辞書。"""
    name: str
    label: str
    updated: list[dict] = field(default_factory=list)   # 処理は STEP_LABELS のキー
    errors: list[dict] = field(default_factory=list)
    todo: list[dict] = field(default_factory=list)      # 【未】にした・Yahoo で送れない送り状。人が直す分
    changed: list[dict] = field(default_factory=list)   # 送った後の変更・古い受注が混ざる（初めてのものだけ）
    stopped: str = ""
    expiry: datetime | None = None
    auth_warning: str = ""                              # Yahoo の認可の期限・公開鍵認証の注意


class DailyState:
    """「1 日 1 回」の通知を、その日に送ったかどうかを店舗ごとに覚える（JSON）。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self._data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            self._data = {}

    def done(self, store: str, key: str, today: date) -> bool:
        return self._data.get(store, {}).get(key) == today.isoformat()

    def mark(self, store: str, key: str, today: date) -> None:
        self._data.setdefault(store, {})[key] = today.isoformat()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise


def build_notices(result: StoreResult, *, now: datetime, state: DailyState, dry_run: bool = False) -> list[dict]:
    """1 店舗の結果から、Chatwork へ送る投稿の一覧を作る。1 日 1 回の分を出したら state に印を付ける（保存は呼び出し側）。

    dry-run では 1 日 1 回の印を付けない（本番の回の通知を止めないため）。
    """
    head = f"{TITLE}[{result.label}]"
    if dry_run:
        head += "[dry-run]"
    stamp = now.strftime("%Y%m%d_%H%M%S")
    today = now.date()
    prefix = f"rakuten_order_{result.name}"
    notices: list[dict] = []

    if result.stopped:
        notices.append(_text(f"{head} 止まりました。理由: {result.stopped}"
                             + (f"（それまでに更新 {len(result.updated)} 件）" if result.updated else "")))

    if result.updated:
        counts = _counts(result.updated)
        verb = "更新する予定です" if dry_run else "更新しました"
        rows = [{**r, "処理": STEP_LABELS.get(r.get("処理"), r.get("処理", ""))} for r in result.updated]
        notices.append(_csv(f"{head} 注文を{verb}（{counts}）。", rows, UPDATED_COLUMNS, f"{prefix}_updated_{stamp}.csv"))

    if result.errors:
        rows = [{**r, "処理": STEP_LABELS.get(r.get("処理"), r.get("処理", ""))} for r in result.errors]
        notices.append(_csv(f"{head} エラーになった注文が {len(rows)} 件あります。管理画面で確認してください。",
                            rows, ERROR_COLUMNS, f"{prefix}_errors_{stamp}.csv"))

    if result.changed:
        notices.append(_csv(f"{head} 自動では送らなかった注文が {len(result.changed)} 件あります"
                            "（送った後に基幹で送り状が変わった・古い受注が混ざる・メモが長すぎる）。基幹と管理画面を確認してください。",
                            result.changed, CHANGED_COLUMNS, f"{prefix}_changed_{stamp}.csv"))

    if result.todo and now.hour >= DAILY_HOUR and not state.done(result.name, KEY_TODO, today):
        notices.append(_csv(f"{head} 人が直す注文が {len(result.todo)} 件あります（送り状 2 件以上・その他の配送会社・"
                            "運送便フラグ・複数倉庫・管理画面に別の送り状番号など）。管理画面で送り状とサブステータスを確認してください。",
                            result.todo, TODO_COLUMNS, f"{prefix}_todo_{stamp}.csv"))
        if not dry_run:
            state.mark(result.name, KEY_TODO, today)

    if result.expiry is not None:
        days = (result.expiry.date() - today).days
        if days < EXPIRY_WARN_DAYS and not state.done(result.name, KEY_EXPIRY, today):
            notices.append(_text(f"{head} licenseKey の期限まで残り {max(days, 0)} 日です（{result.expiry:%Y-%m-%d %H:%M}）。"
                                 "RMS で新しい licenseKey を発行し、認証ファイルを入れ替えてください。"))
            if not dry_run:
                state.mark(result.name, KEY_EXPIRY, today)

    if result.auth_warning and not state.done(result.name, KEY_AUTH, today):
        notices.append(_text(f"{head} {result.auth_warning}"))
        if not dry_run:
            state.mark(result.name, KEY_AUTH, today)
    return notices


def _counts(rows: list[dict]) -> str:
    parts = []
    for step in STEP_ORDER:
        n = sum(1 for r in rows if r.get("処理") == step)
        if n:
            parts.append(f"{STEP_LABELS[step]} {n} 件")
    others = sum(1 for r in rows if r.get("処理") not in STEP_LABELS)
    if others:
        parts.append(f"その他 {others} 件")
    return "、".join(parts)
