"""カート喪失・利益判定の並行確認用の集計（Task C8）。SQLite を読むだけで、書き込まない。

観測日ごとに、夜の取得の結果・カートの状態の件数・区分が分かれて喪失にした件数（他社の割合 50% 以上 100% 未満）と
喪失全体に占める割合・朝の判定の件数を出す。仕様 Open Questions 9（50% の規則の見直し）の材料にする。

    py -3 testtools\\cart_check.py --db <wholesale_alert.db> [--days 14] [--list]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from decimal import Decimal
from pathlib import Path

JUDGES = ("変更可", "補充優先", "見送り", "赤字", "判定不可")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="カート喪失・利益判定の並行確認用の集計（読むだけ）")
    parser.add_argument("--db", type=Path, required=True, help="wholesale_alert.db（サーバーからコピーしたもの）")
    parser.add_argument("--days", type=int, default=14, help="新しい観測日から何日分を出すか（既定 14）")
    parser.add_argument("--list", action="store_true", help="区分が分かれて喪失にした ASIN を観測日ごとに並べる")
    return parser.parse_args(argv)


def is_split(state: str, other_share) -> bool:
    """区分が分かれて喪失にした（他社の割合が 50% 以上 100% 未満）。"""
    if state != "LOST" or other_share in (None, ""):
        return False
    share = Decimal(str(other_share))
    return Decimal(50) <= share < Decimal(100)


def collect(conn: sqlite3.Connection, days: int) -> list[dict]:
    dates = [r[0] for r in conn.execute("SELECT DISTINCT obs_date FROM cart_run ORDER BY obs_date DESC LIMIT ?", (days,))]
    out = []
    for day in sorted(dates):
        run = conn.execute(
            "SELECT status, error, counts FROM cart_run WHERE obs_date = ? ORDER BY run_id DESC LIMIT 1", (day,)
        ).fetchone()
        rows = conn.execute("SELECT asin, state, other_share FROM cart_snapshot WHERE obs_date = ?", (day,)).fetchall()
        states = Counter(state for _, state, _ in rows)
        splits = sorted(asin for asin, state, share in rows if is_split(state, share))
        judges = Counter(r[0] for r in conn.execute("SELECT judge FROM profit_result WHERE run_date = ?", (day,)))
        counts = json.loads(run[2]) if run and run[2] else {}
        out.append({
            "date": day,
            "status": run[0] if run else "—",
            "error": run[1] if run else None,
            "minutes": counts.get("minutes"),
            "states": states,
            "splits": splits,
            "judges": judges,
            "new_cases": conn.execute("SELECT COUNT(*) FROM cart_loss_case WHERE first_seen LIKE ?", (day + "%",)).fetchone()[0],
        })
    return out


def render(days: list[dict], show_list: bool) -> str:
    head = "観測日      取得      分   WON  LOST  NOFEAT UNKNOWN | 区分割れ 割合   | 新規 | " + " ".join(JUDGES)
    lines = [head, "-" * len(head)]
    for d in days:
        lost = d["states"].get("LOST", 0)
        rate = f"{len(d['splits']) / lost * 100:5.1f}%" if lost else "   — "
        judges = " ".join(f"{d['judges'].get(j, 0):>{len(j) * 2}}" for j in JUDGES)
        lines.append(
            f"{d['date']}  {d['status']:<6} {d['minutes'] if d['minutes'] is not None else '—':>5} "
            f"{d['states'].get('WON', 0):>4} {lost:>5} {d['states'].get('NO_FEATURED', 0):>7} {d['states'].get('UNKNOWN', 0):>7} | "
            f"{len(d['splits']):>8} {rate} | {d['new_cases']:>4} | {judges}"
        )
        if d["error"]:
            lines.append(f"            理由: {d['error']}")
        if show_list and d["splits"]:
            lines.append("            区分割れ: " + ", ".join(d["splits"]))
    lines.append("")
    lines.append("区分割れ: 購入者の区分でカートが分かれ、他社の閲覧割合の合計が 50% 以上 100% 未満のため喪失にした ASIN。")
    lines.append("割合 = 区分割れ ÷ LOST。判定の件数は朝の判定（その日に判定した SKU）。")
    return "\n".join(lines)


def main(argv=None) -> int:
    args = parse_args(argv)
    if not args.db.exists():
        print(f"ファイルがありません: {args.db}", file=sys.stderr)
        return 1
    with closing(sqlite3.connect(f"file:{args.db.as_posix()}?mode=ro", uri=True)) as conn:
        days = collect(conn, args.days)
    if not days:
        print("夜の取得の記録がまだありません。")
        return 0
    print(render(days, args.list))
    return 0


if __name__ == "__main__":
    sys.exit(main())
