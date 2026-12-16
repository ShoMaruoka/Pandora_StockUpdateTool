"""注残警告の消し込みのメモを RMS に送る待ち（SQLite の表 rms_memo）を読み書きする（No.51）。

仕様: docs/注残警告_RMSメモ_仕様.md「保存」「注文更新の exe」
待ちを足すのは API（server/OrderWarnings.Api）。ここは rakuten_order_update が送る待ちを読み、結果を書く。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

PENDING, SENT, ERROR, CANCELED, SKIPPED = "pending", "sent", "error", "canceled", "skipped"
MAX_TRIES = 3  # 通信のエラーでやり直す回数。超えたら送らない（skipped）にして知らせる
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True)
class MemoJob:
    id: int
    order_ref: str
    memo: str
    tries: int


def db_path(root: Path) -> Path:
    """注残取込と同じ設定（settings.json の ORDER_WARNINGS_DB）。無ければ <root>/data/order_warnings/order_warnings.db。"""
    settings = root / "settings.json"
    if not settings.exists():
        settings = root / "tools" / "settings.json"
    data = {}
    if settings.exists():
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
    configured = str(data.get("ORDER_WARNINGS_DB") or "").strip()
    return Path(configured) if configured else root / "data" / "order_warnings" / "order_warnings.db"


def load_jobs(db: Path) -> list[MemoJob]:
    """送る待ち（pending と error）を古い順に。DB や表が無ければ空（作らない。5 分ごとの回を軽くするため）。"""
    db = Path(db)
    if not db.exists():
        return []
    with closing(sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)) as conn:
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rms_memo'").fetchone()
        if not exists:
            return []
        rows = conn.execute(
            "SELECT id, order_ref, memo, tries FROM rms_memo WHERE status IN (?, ?) ORDER BY id", (PENDING, ERROR)
        ).fetchall()
    return [MemoJob(int(r[0]), str(r[1]).strip(), str(r[2]), int(r[3])) for r in rows]


class MemoQueue:
    """送る待ちの結果を書く。dry-run では書かない。"""

    def __init__(self, db: Path, jobs: list[MemoJob], *, dry_run: bool):
        self.db = Path(db)
        self.jobs = jobs
        self.dry_run = dry_run

    def for_prefix(self, prefix: str) -> list[MemoJob]:
        return [j for j in self.jobs if j.order_ref.startswith(prefix + "-")]

    def mark(self, job: MemoJob, status: str, now: datetime, reason: str = "", *, tried: bool = True) -> None:
        if self.dry_run:
            return
        from order_warnings_store import connect

        with closing(connect(self.db)) as conn:
            with conn:
                # 送る前に画面で戻した（canceled）ものは上書きしない
                conn.execute(
                    "UPDATE rms_memo SET status = ?, sent_at = ?, tries = tries + ?, reason = ? "
                    "WHERE id = ? AND status IN (?, ?)",
                    (status, now.strftime(TIME_FORMAT) if status == SENT else None, 1 if tried else 0,
                     reason or None, job.id, PENDING, ERROR),
                )
