"""注残の警告一覧の SQLite に、取込結果の警告の行を足す（docs/注残警告一覧_仕様.md「保存」）。

注残取込（logiless_mall_import）が、取り込みに成功した回だけ呼ぶ。人の消し込み・ユーザーは API（server/OrderWarnings.Api）が書き、
原因が解消した警告の自動の消し込み（No.57）だけをここが書く。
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
EXTRA_COLUMNS = (  # 発注の目安（No.57）。無ければ NULL
    ("仕入先CD", "supplier_cd"),
    ("仕入先名", "supplier_name"),
    ("受付時間", "cutoff"),
    ("不足数", "shortage"),
)
ADDED_COLUMNS = (  # 前の版の warning に無い列。API（WarningStore.AddedColumns）と同じにする
    ("supplier_cd", "TEXT"),
    ("supplier_name", "TEXT"),
    ("cutoff", "TEXT"),
    ("shortage", "INTEGER"),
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
    -- 発注の目安（No.57）。前の版の DB には、開いたときに足す（ALTER TABLE）
    supplier_cd TEXT,
    supplier_name TEXT,
    cutoff TEXT,
    shortage INTEGER,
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
-- 取り込んだ回ごとの件数（No.57）。warnings は Chatwork の取込結果の「警告・エラー」と同じ数（入荷予定は入れない）
CREATE TABLE IF NOT EXISTS import_run (
    csv_name TEXT PRIMARY KEY,
    imported_at TEXT NOT NULL,
    successes INTEGER NOT NULL,
    warnings INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_import_run_at ON import_run (imported_at);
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
    add_missing_columns(conn)
    return conn


def add_missing_columns(conn: sqlite3.Connection) -> None:
    """前の版で作られた warning に、足りない列を足す（CREATE TABLE IF NOT EXISTS は列を足さない）。"""
    have = {row[1] for row in conn.execute("PRAGMA table_info(warning)")}
    for name, kind in ADDED_COLUMNS:
        if name in have:
            continue
        try:
            conn.execute(f"ALTER TABLE warning ADD COLUMN {name} {kind}")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc):  # 同時に開いた API が先に足した
                raise


def save(db_path: Path, rows: list[dict], csv_name: str, now: datetime) -> int:
    """取込結果の警告の行を未処理で足し、足した数を返す。同じ CSV の同じ行は足さない。
    行が無ければ何もしない（ファイルも開かない）。ついでに、済みにしてから半年たった行を消す。"""
    if not rows:
        return 0
    at = now.strftime(TIME_FORMAT)
    values = [(at, csv_name, *(str(row.get(key) or "").strip() for key, _ in COLUMNS),
               *(row.get(key) if row.get(key) != "" else None for key, _ in EXTRA_COLUMNS)) for row in rows]
    columns = ["imported_at", "csv_name", *(column for _, column in (*COLUMNS, *EXTRA_COLUMNS))]
    with closing(connect(db_path)) as conn:
        with conn:  # 1 トランザクション
            before = conn.total_changes
            conn.executemany(
                f"INSERT OR IGNORE INTO warning ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                values,
            )
            added = conn.total_changes - before
            purge(conn, now)
    return added


def save_run(db_path: Path, csv_name: str, now: datetime, successes: int, warnings: int) -> None:
    """取り込んだ回の件数を残す（警告が 0 件の回も）。同じ CSV は 1 回だけ。"""
    with closing(connect(db_path)) as conn:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO import_run (csv_name, imported_at, successes, warnings) VALUES (?, ?, ?, ?)",
                (csv_name, now.strftime(TIME_FORMAT), successes, warnings),
            )
            purge(conn, now)


def open_rows(db_path: Path, since: datetime) -> list[dict]:
    """自動の消し込みの対象: since 以降に取り込んだ未処理の行。人が「戻す」にしたことのある行は入れない。
    読むだけで、DB が無くても作らない（--dry-run でも使う）。"""
    db_path = Path(db_path)
    if not db_path.exists():
        return []
    names = ("id", "category", "order_no", "order_ref", "line_no")
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)) as conn:
        rows = conn.execute(
            f"SELECT {', '.join(names)} FROM warning w WHERE status = 'open' AND imported_at >= ? "
            "AND NOT EXISTS (SELECT 1 FROM warning_event e WHERE e.warning_id = w.id AND e.action = 'reopen') ORDER BY id",
            (since.strftime(TIME_FORMAT),),
        ).fetchall()
    return [dict(zip(names, (row[0], *(str(value).strip() for value in row[1:])))) for row in rows]


def auto_resolve(db_path: Path, reasons: dict[int, str], now: datetime) -> int:
    """{ID: 理由} の行を自動で済みにし、した数を返す。処理者は空（画面では「自動」）、理由はメモと履歴に残す。
    調べてから書くまでの間に人が済みにした行・戻した行には触らない。"""
    if not reasons:
        return 0
    at = now.strftime(TIME_FORMAT)
    done = 0
    with closing(connect(db_path)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for warning_id, reason in reasons.items():
                changed = conn.execute(
                    "UPDATE warning SET status = 'done', resolved_by = NULL, resolved_at = ?, memo = ? WHERE id = ? AND status = 'open' "
                    "AND NOT EXISTS (SELECT 1 FROM warning_event e WHERE e.warning_id = warning.id AND e.action = 'reopen')",
                    (at, f"自動: {reason}", warning_id),
                ).rowcount
                if changed:
                    conn.execute(
                        "INSERT INTO warning_event (warning_id, action, user_id, at, memo) VALUES (?, 'auto', NULL, ?, ?)",
                        (warning_id, at, f"自動: {reason}"),
                    )
                    done += 1
    return done


def purge(conn: sqlite3.Connection, now: datetime) -> None:
    """済みにしてから KEEP_DONE を過ぎた行と、その履歴を消す。コミットは呼び出し側。"""
    cutoff = (now - KEEP_DONE).strftime(TIME_FORMAT)
    old = "SELECT id FROM warning WHERE status = 'done' AND resolved_at < ?"
    conn.execute(f"DELETE FROM warning_event WHERE warning_id IN ({old})", (cutoff,))
    conn.execute("DELETE FROM warning WHERE status = 'done' AND resolved_at < ?", (cutoff,))
    # RMS の送る待ちも、終わったもの（送った・取り消した・送らない）は同じ期間で消す。送る待ち・エラーは消さない
    conn.execute("DELETE FROM rms_memo WHERE status IN ('sent', 'canceled', 'skipped') AND created_at < ?", (cutoff,))
    conn.execute("DELETE FROM import_run WHERE imported_at < ?", (cutoff,))
