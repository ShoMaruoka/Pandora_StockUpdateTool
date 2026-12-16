"""注残の警告一覧の SQLite に、取込結果の警告の行を足す（docs/注残警告一覧_仕様.md「保存」）。

注残取込（logiless_mall_import）が、取り込みに成功した回だけ呼ぶ。消し込み・ユーザーは API（server/OrderWarnings.Api）が書く。
表の定義は server/OrderWarnings.Api/schema.sql が正。exe に同梱しないので同じ文をここに持ち、テストでずれないことを確かめる。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

KEEP_DONE = timedelta(days=183)  # 済みにしてから半年で消す（2026-12-11 決定）。未処理は消さない
BUSY_TIMEOUT_MS = 5000  # API が書いている間は待つ
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
COLUMNS = (  # 取込結果の警告の列 → 表の列
    ("区分", "category"),
    ("受注番号", "order_no"),
    ("注文番号", "order_ref"),
    ("明細番号", "line_no"),
    ("WebCD", "webcd"),
    ("内容", "content"),
)

SCHEMA = """
-- 注残の警告一覧（docs/注残警告一覧_仕様.md「保存」）。API と注残取込（tools/order_warnings_store.py）が同じ文を流す。
-- 変えるときは tools/order_warnings_store.py の SCHEMA も同じにする（tests/test_order_warnings_store.py で確かめる）。
-- 日時はサーバーのローカル時刻の 'YYYY-MM-DD HH:MM:SS'。
CREATE TABLE IF NOT EXISTS app_user (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    is_admin INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS warning (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    imported_at TEXT NOT NULL,
    csv_name TEXT NOT NULL,
    category TEXT NOT NULL,
    order_no TEXT NOT NULL DEFAULT '',
    order_ref TEXT NOT NULL DEFAULT '',
    line_no TEXT NOT NULL DEFAULT '',
    webcd TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
    resolved_by INTEGER REFERENCES app_user (id),
    resolved_at TEXT,
    memo TEXT,
    UNIQUE (csv_name, category, order_no, order_ref, line_no, webcd, content)
);
CREATE INDEX IF NOT EXISTS ix_warning_status ON warning (status, imported_at);
CREATE INDEX IF NOT EXISTS ix_warning_order ON warning (order_no);
CREATE TABLE IF NOT EXISTS warning_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    warning_id INTEGER NOT NULL REFERENCES warning (id),
    action TEXT NOT NULL,
    user_id INTEGER REFERENCES app_user (id),
    at TEXT NOT NULL,
    memo TEXT
);
CREATE INDEX IF NOT EXISTS ix_warning_event_warning ON warning_event (warning_id);
-- 消し込みのメモを RMS のひとことメモに書く送る待ち（docs/注残警告_RMSメモ_仕様.md「保存」）。API が足し、rakuten_order_update が送る。
-- created_at は消し込んだ warning.resolved_at と同じ値（画面で行と結び付ける）。
CREATE TABLE IF NOT EXISTS rms_memo (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_ref TEXT NOT NULL,
    memo TEXT NOT NULL,
    user_id INTEGER REFERENCES app_user (id),
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'error', 'canceled', 'skipped')),
    sent_at TEXT,
    tries INTEGER NOT NULL DEFAULT 0,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS ix_rms_memo_status ON rms_memo (status, id);
CREATE INDEX IF NOT EXISTS ix_rms_memo_order ON rms_memo (order_ref);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    """DB を開き、表が無ければ作る。フォルダが無ければ作る。"""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode = WAL")  # 画面が読んでいる間も書ける
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def save(db_path: Path, rows: list[dict], csv_name: str, now: datetime) -> int:
    """取込結果の警告の行を未処理で足し、足した数を返す。同じ CSV の同じ行は足さない。
    行が無ければ何もしない（ファイルも開かない）。ついでに、済みにしてから半年たった行を消す。"""
    if not rows:
        return 0
    at = now.strftime(TIME_FORMAT)
    values = [(at, csv_name, *(str(row.get(key) or "").strip() for key, _ in COLUMNS)) for row in rows]
    with closing(connect(db_path)) as conn:
        with conn:  # 1 トランザクション
            before = conn.total_changes
            conn.executemany(
                "INSERT OR IGNORE INTO warning (imported_at, csv_name, "
                + ", ".join(column for _, column in COLUMNS)
                + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )
            added = conn.total_changes - before
            purge(conn, now)
    return added


def purge(conn: sqlite3.Connection, now: datetime) -> None:
    """済みにしてから KEEP_DONE を過ぎた行と、その履歴を消す。コミットは呼び出し側。"""
    cutoff = (now - KEEP_DONE).strftime(TIME_FORMAT)
    old = "SELECT id FROM warning WHERE status = 'done' AND resolved_at < ?"
    conn.execute(f"DELETE FROM warning_event WHERE warning_id IN ({old})", (cutoff,))
    conn.execute("DELETE FROM warning WHERE status = 'done' AND resolved_at < ?", (cutoff,))
    # RMS の送る待ちも、終わったもの（送った・取り消した・送らない）は同じ期間で消す。送る待ち・エラーは消さない
    conn.execute("DELETE FROM rms_memo WHERE status IN ('sent', 'canceled', 'skipped') AND created_at < ?", (cutoff,))
