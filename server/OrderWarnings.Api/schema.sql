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
