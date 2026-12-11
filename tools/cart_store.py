"""カート喪失・利益判定の SQLite（Task C5）。卸在庫チェックと同じファイル（data/wholesale_alert.db）にテーブルを足す。

深夜の cart_watch が観測日ごとに出品・カート・手数料を書き、朝の wholesale_alert が読む。
- 金額は Decimal を文字列で残す（丸めない）。不明は NULL（0 にしない）。
- 同じ観測日に取り直したら、その日の行を置き換える（二重にならない）。実行の記録 cart_run は毎回足す。
- 保持は 90 日。卸在庫チェックのテーブルには触れない。
仕様: docs/カート喪失・利益判定_仕様.md「保存」
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

KEEP_DAYS = 90

SCHEMA = """
CREATE TABLE IF NOT EXISTS cart_run (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL, finished_at TEXT, obs_date TEXT NOT NULL,
    status TEXT NOT NULL, error TEXT, counts TEXT
);
CREATE TABLE IF NOT EXISTS listing_snapshot (
    obs_date TEXT NOT NULL, sku TEXT NOT NULL, asin TEXT, jan TEXT, name TEXT,
    price TEXT, quantity INTEGER, points TEXT, shipping_group TEXT, shipping_kind TEXT,
    status TEXT, active INTEGER NOT NULL, own_shipping TEXT, own_points TEXT,
    PRIMARY KEY (obs_date, sku)
);
CREATE TABLE IF NOT EXISTS cart_snapshot (
    obs_date TEXT NOT NULL, asin TEXT NOT NULL, fetched_at TEXT NOT NULL, state TEXT NOT NULL,
    other_share TEXT, seller_id TEXT, price TEXT, shipping TEXT, points TEXT, fulfillment TEXT, share TEXT, error TEXT,
    PRIMARY KEY (obs_date, asin)
);
CREATE TABLE IF NOT EXISTS cart_judge_run (
    run_date TEXT PRIMARY KEY, through TEXT NOT NULL, judged_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cart_loss_case (
    case_id INTEGER PRIMARY KEY AUTOINCREMENT, asin TEXT NOT NULL,
    first_seen TEXT NOT NULL, last_won TEXT, last_seen TEXT NOT NULL, state TEXT NOT NULL,
    stale INTEGER NOT NULL, resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS profit_result (
    run_date TEXT NOT NULL, sku TEXT NOT NULL, asin TEXT NOT NULL, judge TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (run_date, sku)
);
CREATE TABLE IF NOT EXISTS fee_estimate (
    obs_date TEXT NOT NULL, sku TEXT NOT NULL, price TEXT NOT NULL, fee TEXT NOT NULL, fetched_at TEXT NOT NULL,
    PRIMARY KEY (obs_date, sku)
);
"""


def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    return conn


def _text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _dec(text: str | None) -> Decimal | None:
    return None if text is None else Decimal(text)


def save_watch(
    path: Path,
    *,
    started_at: str,
    finished_at: str,
    obs_date: str,
    listings: list[dict],
    pricing: dict[str, dict],
    states: dict[str, dict],
    fees: dict[str, dict],
    counts: dict,
    status: str,
) -> int:
    """深夜の観測を 1 トランザクションで保存し、実行ID を返す。古い行もここで消す。"""
    with closing(open_db(path)) as conn, conn:
        for table in ("listing_snapshot", "cart_snapshot", "fee_estimate"):
            conn.execute(f"DELETE FROM {table} WHERE obs_date = ?", (obs_date,))
        rows = []
        for item in listings:
            own = pricing.get(item["sku"]) or {}
            rows.append((
                obs_date, item["sku"], item["asin"] or own.get("asin") or "", item.get("jan"), item.get("name"),
                _text(item.get("price")), item.get("quantity"), _text(item.get("points")),
                item.get("shipping_group"), item.get("shipping_kind"), item.get("status"), int(bool(item.get("active"))),
                _text(own.get("shipping")), _text(own.get("points")),
            ))
        conn.executemany("INSERT INTO listing_snapshot VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        rows = []
        for asin, entry in states.items():
            featured = entry.get("featured") or {}
            rows.append((
                obs_date, asin, finished_at, entry["state"], _text(entry.get("other_share")),
                featured.get("seller_id"), _text(featured.get("price")), _text(featured.get("shipping")),
                _text(featured.get("points")), featured.get("fulfillment"), _text(featured.get("share")), entry.get("error"),
            ))
        conn.executemany("INSERT INTO cart_snapshot VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.executemany(
            "INSERT INTO fee_estimate VALUES (?,?,?,?,?)",
            [(obs_date, sku, _text(v["price"]), _text(v["fee"]), finished_at) for sku, v in fees.items()],
        )
        cursor = conn.execute(
            "INSERT INTO cart_run (started_at, finished_at, obs_date, status, error, counts) VALUES (?,?,?,?,?,?)",
            (started_at, finished_at, obs_date, status, None, json.dumps(counts, ensure_ascii=False)),
        )
        _prune(conn, obs_date)
        return int(cursor.lastrowid)


def save_failure(path: Path, *, started_at: str, finished_at: str, obs_date: str, error: str) -> int:
    """失敗した実行を cart_run にだけ残す。観測は書かない（前回の観測が残る）。"""
    with closing(open_db(path)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO cart_run (started_at, finished_at, obs_date, status, error) VALUES (?,?,?,?,?)",
            (started_at, finished_at, obs_date, "失敗", error),
        )
        return int(cursor.lastrowid)


def _prune(conn, today: str) -> None:
    limit = (date.fromisoformat(today) - timedelta(days=KEEP_DAYS)).isoformat()
    for table in ("listing_snapshot", "cart_snapshot", "fee_estimate", "cart_run"):
        conn.execute(f"DELETE FROM {table} WHERE obs_date < ?", (limit,))
    conn.execute("DELETE FROM profit_result WHERE run_date < ?", (limit,))
    conn.execute("DELETE FROM cart_judge_run WHERE run_date < ?", (limit,))
    conn.execute("DELETE FROM cart_loss_case WHERE resolved_at IS NOT NULL AND resolved_at < ?", (limit,))


def _when(text: str | None):
    """案件の日時。観測日（YYYY-MM-DD）は文字列のまま、日時は datetime にする。"""
    if text is None or len(text) == 10:
        return text
    return datetime.fromisoformat(text)


def _stamp(value) -> str | None:
    return value.isoformat(timespec="seconds") if isinstance(value, datetime) else value


def load_open_cases(path: Path) -> dict[str, dict]:
    """解消していない喪失案件。ASIN → 案件（cart_rules.update_cases に渡す形）。"""
    if not path.exists():
        return {}
    with closing(open_db(path)) as conn:
        rows = conn.execute(
            "SELECT case_id, asin, first_seen, last_won, last_seen, state, stale FROM cart_loss_case WHERE resolved_at IS NULL"
        ).fetchall()
    return {
        asin: {"case_id": case_id, "asin": asin, "first_seen": _when(first), "last_won": _when(won),
               "last_seen": _when(seen), "state": state, "stale": bool(stale), "resolved_at": None}
        for case_id, asin, first, won, seen, state, stale in rows
    }


def save_cases(path: Path, *, today: str, open_cases: dict[str, dict], resolved: list[dict], results: list[dict],
               through: str | None = None, judged_at: str | None = None) -> None:
    """朝の判定の結果を 1 トランザクションで保存する。同じ日の再実行では、その日の利益の結果を置き換える。

    through は、この朝にたどり終えた観測日（次の朝はこの日から続きをたどる）。
    """
    with closing(open_db(path)) as conn, conn:
        if through:
            conn.execute("INSERT OR REPLACE INTO cart_judge_run VALUES (?,?,?)", (today, through, judged_at or today))
        for case in [*open_cases.values(), *resolved]:
            values = (_stamp(case["first_seen"]), _stamp(case.get("last_won")), _stamp(case["last_seen"]),
                      case["state"], int(bool(case.get("stale"))), _stamp(case.get("resolved_at")))
            if case.get("case_id"):
                conn.execute(
                    "UPDATE cart_loss_case SET first_seen=?, last_won=?, last_seen=?, state=?, stale=?, resolved_at=? WHERE case_id=?",
                    (*values, case["case_id"]),
                )
            else:
                cursor = conn.execute(
                    "INSERT INTO cart_loss_case (first_seen, last_won, last_seen, state, stale, resolved_at, asin) VALUES (?,?,?,?,?,?,?)",
                    (*values, case["asin"]),
                )
                case["case_id"] = int(cursor.lastrowid)
        conn.execute("DELETE FROM profit_result WHERE run_date = ?", (today,))
        conn.executemany(
            "INSERT INTO profit_result VALUES (?,?,?,?,?)",
            [(today, row["sku"], row["asin"], row["judge"], json.dumps(row, ensure_ascii=False)) for row in results],
        )
        _prune(conn, today)


def judged_through(path: Path, before: str | None = None) -> str | None:
    """朝の判定がたどり終えた観測日（before を渡せば、その日より前の朝の分）。

    たどった日を残す前の exe（2026-12-11 まで）が動いた朝は、その朝の日（利益の結果の日）を
    たどり終えた日と見なす。前の exe はその朝の観測だけを見ていたため。
    （利益の結果が 1 行も無い朝は分からないので、次の朝はその日の観測からになる）
    """
    if not path.exists():
        return None
    limit = before or "9999-12-31"
    with closing(open_db(path)) as conn:
        days = [
            conn.execute("SELECT MAX(through) FROM cart_judge_run WHERE run_date < ?", (limit,)).fetchone()[0],
            conn.execute("SELECT MAX(run_date) FROM profit_result WHERE run_date < ?", (limit,)).fetchone()[0],
        ]
    days = [d for d in days if d]
    return max(days) if days else None


def obs_days(path: Path, start: str, until: str) -> list[tuple[str, datetime]]:
    """start〜until の、観測を保存できた日（失敗を除く）と、その観測を取り始めた時刻。古い順。"""
    if not path.exists():
        return []
    with closing(open_db(path)) as conn:
        rows = conn.execute(
            "SELECT obs_date, started_at FROM cart_run WHERE obs_date BETWEEN ? AND ? AND status <> '失敗' ORDER BY obs_date, run_id",
            (start, until),
        ).fetchall()
    latest = {day: at for day, at in rows}  # 同じ日に流し直したときは最後の回
    return [(day, datetime.fromisoformat(latest[day])) for day in sorted(latest)]


def load_states(path: Path, obs_date: str) -> dict[str, str]:
    """観測日の ASIN ごとのカートの状態だけ（案件をたどる用）。"""
    with closing(open_db(path)) as conn:
        return dict(conn.execute("SELECT asin, state FROM cart_snapshot WHERE obs_date = ?", (obs_date,)).fetchall())


def resolved_since(path: Path, since: str | None) -> set[int]:
    """since より後の観測で解消した案件の ID（同じ日の再実行でも解消の数が変わらないように）。"""
    if not path.exists():
        return set()
    with closing(open_db(path)) as conn:
        rows = conn.execute(
            "SELECT case_id FROM cart_loss_case WHERE resolved_at IS NOT NULL AND substr(resolved_at, 1, 10) > ?", (since or "",)
        ).fetchall()
    return {r[0] for r in rows}


def latest_obs_date(path: Path, until: str) -> str | None:
    """until 以前で、最後に観測を保存できた日（失敗を除く）。"""
    if not path.exists():
        return None
    with closing(open_db(path)) as conn:
        row = conn.execute(
            "SELECT MAX(obs_date) FROM cart_run WHERE obs_date <= ? AND status <> '失敗'", (until,)
        ).fetchone()
    return row[0] if row else None


def _run(row) -> dict | None:
    if row is None:
        return None
    keys = ("run_id", "started_at", "finished_at", "obs_date", "status", "error", "counts")
    run = dict(zip(keys, row))
    run["counts"] = json.loads(run["counts"]) if run["counts"] else {}
    return run


def last_run(path: Path) -> dict | None:
    if not path.exists():
        return None
    with closing(open_db(path)) as conn:
        return _run(conn.execute("SELECT * FROM cart_run ORDER BY run_id DESC LIMIT 1").fetchone())


def load_watch(path: Path, obs_date: str) -> dict | None:
    """観測日 obs_date の出品・カート・手数料。成功した観測が無ければ None。"""
    if not path.exists():
        return None
    with closing(open_db(path)) as conn:
        run = _run(conn.execute(
            "SELECT * FROM cart_run WHERE obs_date = ? AND status <> '失敗' ORDER BY run_id DESC LIMIT 1", (obs_date,)
        ).fetchone())
        if run is None:
            return None
        listings = [
            {"sku": r[1], "asin": r[2], "jan": r[3], "name": r[4], "price": _dec(r[5]), "quantity": r[6],
             "points": _dec(r[7]), "shipping_group": r[8], "shipping_kind": r[9], "status": r[10],
             "active": bool(r[11]), "own_shipping": _dec(r[12]), "own_points": _dec(r[13])}
            for r in conn.execute("SELECT * FROM listing_snapshot WHERE obs_date = ? ORDER BY sku", (obs_date,))
        ]
        states = {}
        for r in conn.execute("SELECT * FROM cart_snapshot WHERE obs_date = ?", (obs_date,)):
            featured = None
            if r[5] is not None:
                featured = {"seller_id": r[5], "price": _dec(r[6]), "shipping": _dec(r[7]), "points": _dec(r[8]),
                            "fulfillment": r[9], "share": _dec(r[10])}
            states[r[1]] = {"state": r[3], "fetched_at": r[2], "other_share": _dec(r[4]), "featured": featured, "error": r[11]}
        fees = {r[0]: {"price": _dec(r[1]), "fee": _dec(r[2])}
                for r in conn.execute("SELECT sku, price, fee FROM fee_estimate WHERE obs_date = ?", (obs_date,))}
    return {"run": run, "listings": listings, "states": states, "fees": fees}


def last_normal(path: Path, before: str) -> dict[str, dict]:
    """観測日 before より前の、ASIN ごとの最後の正常な観測（UNKNOWN を除く）。{"state", "at"（観測日）}"""
    if not path.exists():
        return {}
    with closing(open_db(path)) as conn:
        rows = conn.execute(
            "SELECT asin, state, obs_date FROM cart_snapshot WHERE obs_date < ? AND state <> 'UNKNOWN' ORDER BY obs_date",
            (before,),
        ).fetchall()
    return {asin: {"state": state, "at": day} for asin, state, day in rows}
