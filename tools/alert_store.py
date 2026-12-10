"""卸在庫チェックの SQLite。在庫・発注残・日別販売・実行・結果を残し、履歴を読み出す。

書き込みは save_run の 1 回だけで、1 トランザクションにまとめる。途中で失敗したら何も残らない。
仕様: docs/卸在庫チェック_仕様.md「SQLite」
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from alert_publish import json_safe
from alert_rules import RULE_VERSION, SET_SKU, date_shift

KEEP_STOCK_DAYS = 30
KEEP_DAYS = 90
WAREHOUSES = {"g": 120, "h": 400, "i": 405, "j": 110}

SCHEMA = """
CREATE TABLE IF NOT EXISTS stock_snapshot (
    stock_date TEXT NOT NULL, webcd TEXT NOT NULL, product_cd TEXT,
    yoko INTEGER, yao INTEGER, yao2 INTEGER, west INTEGER, total INTEGER,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (stock_date, webcd)
);
CREATE TABLE IF NOT EXISTS order_backlog (
    stock_date TEXT NOT NULL, webcd TEXT NOT NULL, warehouse_cd INTEGER NOT NULL,
    qty INTEGER, due_date TEXT,
    PRIMARY KEY (stock_date, webcd, warehouse_cd)
);
CREATE TABLE IF NOT EXISTS sales_daily (
    sale_date TEXT NOT NULL, sku TEXT NOT NULL, name TEXT, webcd TEXT,
    qty INTEGER NOT NULL, units INTEGER, fetched_at TEXT NOT NULL,
    PRIMARY KEY (sale_date, sku)
);
CREATE TABLE IF NOT EXISTS sales_coverage (
    sale_date TEXT PRIMARY KEY, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL, finished_at TEXT, stock_date TEXT, start_date TEXT, end_date TEXT,
    params TEXT, rule_version TEXT, source TEXT, status TEXT NOT NULL, error TEXT, counts TEXT
);
CREATE TABLE IF NOT EXISTS alert_result (
    run_id INTEGER NOT NULL, webcd TEXT NOT NULL, status TEXT, order_status TEXT, data TEXT NOT NULL,
    PRIMARY KEY (run_id, webcd)
);
"""


def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    return conn


def _replace_stock(conn, day: str, stock: dict, fetched_at: str) -> None:
    conn.execute("DELETE FROM stock_snapshot WHERE stock_date = ?", (day,))
    conn.executemany(
        "INSERT INTO stock_snapshot VALUES (?,?,?,?,?,?,?,?,?)",
        [(day, code, g["jan"], g["g"], g["h"], g["i"], g["j"], g["stock"], fetched_at) for code, g in stock.items()],
    )


def _replace_backlog(conn, day: str, backlog: dict) -> None:
    conn.execute("DELETE FROM order_backlog WHERE stock_date = ?", (day,))
    rows = []
    for code, entry in backlog.items():
        qty, due = entry.get("qty") or {}, entry.get("due") or {}
        for key in sorted(set(qty) | set(due)):
            rows.append((day, code, WAREHOUSES[key], qty.get(key, 0), due.get(key)))
    conn.executemany("INSERT INTO order_backlog VALUES (?,?,?,?,?)", rows)


def _replace_sales(conn, start: str, end: str, orders: list[dict], stock: dict, fetched_at: str) -> None:
    """start〜end の販売を、取り直した分で置き換える（同じ日を取り直しても二重にならない）。"""
    totals: dict[tuple[str, str], dict] = {}
    for order in orders:
        if not start <= order["date"] <= end:
            continue
        entry = totals.setdefault((order["date"], order["sku"]), {"name": order["name"], "qty": 0})
        entry["qty"] += order["q"]
    conn.execute("DELETE FROM sales_daily WHERE sale_date BETWEEN ? AND ?", (start, end))
    rows = []
    for (day, sku), entry in sorted(totals.items()):
        webcd, multiplier = _match(sku, stock)
        units = entry["qty"] * multiplier if webcd else None
        rows.append((day, sku, entry["name"], webcd, entry["qty"], units, fetched_at))
    conn.executemany("INSERT INTO sales_daily VALUES (?,?,?,?,?,?,?)", rows)
    # Amazon から取った日（販売が 0 件の日も）。7／14／30 日の比較で「データの無い日」と分けるため（Task C9）
    days, day = [], start
    while day <= end:
        days.append((day, fetched_at))
        day = date_shift(day, 1)
    conn.executemany("INSERT OR REPLACE INTO sales_coverage VALUES (?,?)", days)


def _match(sku: str, stock: dict) -> tuple[str | None, int]:
    if sku in stock:
        return sku, 1
    found = SET_SKU.match(sku)
    if found and found.group(1) in stock:
        return found.group(1), int(found.group(2))
    return None, 1


def save_run(
    path: Path,
    *,
    started_at: str,
    finished_at: str,
    today: str,
    params: dict,
    source: str,
    result: dict,
    stock: dict,
    backlog: dict,
    orders: list[dict],
    sales_start: str,
    counts: dict,
    fetched_at: str,
) -> int:
    """成功した実行を 1 トランザクションで保存し、実行ID を返す。古い行もここで消す。"""
    with closing(open_db(path)) as conn, conn:
        day = result["stockDate"]
        _replace_stock(conn, day, stock, fetched_at)
        _replace_backlog(conn, day, backlog)
        _replace_sales(conn, sales_start, result["end"], orders, stock, fetched_at)
        cursor = conn.execute(
            "INSERT INTO run (started_at, finished_at, stock_date, start_date, end_date, params, rule_version, source, status, error, counts)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (started_at, finished_at, day, result["start"], result["end"], json.dumps(params, ensure_ascii=False), RULE_VERSION, source, "成功", None, json.dumps(counts, ensure_ascii=False)),
        )
        run_id = int(cursor.lastrowid)
        conn.executemany(
            "INSERT INTO alert_result VALUES (?,?,?,?,?)",
            [(run_id, g["code"], g.get("status"), g.get("orderStatus"), json.dumps(json_safe(g), ensure_ascii=False, allow_nan=False)) for g in result["alerts"]],
        )
        _prune(conn, today)
        return run_id


def save_failure(path: Path, *, started_at: str, finished_at: str, params: dict, source: str, error: str) -> int:
    """失敗した実行を run にだけ残す。在庫・販売・結果は書かない。"""
    with closing(open_db(path)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO run (started_at, finished_at, params, rule_version, source, status, error) VALUES (?,?,?,?,?,?,?)",
            (started_at, finished_at, json.dumps(params, ensure_ascii=False), RULE_VERSION, source, "失敗", error),
        )
        return int(cursor.lastrowid)


def _prune(conn, today: str) -> None:
    stock_limit, limit = date_shift(today, -KEEP_STOCK_DAYS), date_shift(today, -KEEP_DAYS)
    conn.execute("DELETE FROM stock_snapshot WHERE stock_date < ?", (stock_limit,))
    conn.execute("DELETE FROM order_backlog WHERE stock_date < ?", (stock_limit,))
    conn.execute("DELETE FROM sales_daily WHERE sale_date < ?", (limit,))
    conn.execute("DELETE FROM sales_coverage WHERE sale_date < ?", (limit,))
    conn.execute("DELETE FROM alert_result WHERE run_id IN (SELECT run_id FROM run WHERE started_at < ?)", (limit,))
    conn.execute("DELETE FROM run WHERE started_at < ?", (limit,))


def load_history(path: Path, day: str) -> list[dict]:
    """在庫取得日 day より前 7 日以内の在庫の合計。add_trends に渡す形（昇順）。"""
    if not path.exists():
        return []
    with closing(open_db(path)) as conn:
        rows = conn.execute(
            "SELECT stock_date, webcd, total FROM stock_snapshot WHERE stock_date >= ? AND stock_date < ? ORDER BY stock_date",
            (date_shift(day, -7), day),
        ).fetchall()
    history: dict[str, dict] = {}
    for stock_date, webcd, total in rows:
        history.setdefault(stock_date, {"date": stock_date, "stock": {}})["stock"][webcd] = total
    return list(history.values())


def load_sales(path: Path, start: str, end: str) -> list[dict]:
    """保存してある販売を、calculate に渡す注文の形で返す（日・SKU ごとに 1 行）。"""
    if not path.exists():
        return []
    with closing(open_db(path)) as conn:
        rows = conn.execute(
            "SELECT sale_date, sku, name, qty FROM sales_daily WHERE sale_date BETWEEN ? AND ? ORDER BY sale_date, sku",
            (start, end),
        ).fetchall()
    return [{"sku": sku, "name": name or "", "date": day, "q": qty} for day, sku, name, qty in rows]


def sales_dates(path: Path, start: str, end: str) -> set[str]:
    """start〜end のうち、販売を保存してある日。"""
    if not path.exists():
        return set()
    with closing(open_db(path)) as conn:
        return {r[0] for r in conn.execute("SELECT DISTINCT sale_date FROM sales_daily WHERE sale_date BETWEEN ? AND ?", (start, end))}
