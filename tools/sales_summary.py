"""7／14／30 日の販売比較（Task C9、v2.0 23.2）。画面の「販売実績・履歴」とカート喪失の詳細に出す。

- 3 つの期間の終わりは同じ日（JST で終わった日＝発注判定の集計の終わりと同じ）。
- Amazon から取った日（sales_coverage）と、販売があった日を分けて数える。取っていない日がある期間は
  「期間不足」（数を出さない）。取った日に販売が無ければ 0 個として数える。
- 既存の発注判定の日販には使わない（表示だけ）。
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

from alert_rules import date_shift

WINDOWS = (7, 14, 30)


def summarize(sales: list[dict], covered: set[str], end: str) -> dict:
    """sales は {sku, name, date, q}（日・SKU ごと）。covered は Amazon から取った日。"""
    longest = max(WINDOWS)
    first = date_shift(end, 1 - longest)
    windows = []
    for days in WINDOWS:
        start = date_shift(end, 1 - days)
        span = [date_shift(end, -i) for i in range(days)]
        missing = sorted(d for d in span if d not in covered)
        windows.append({"days": days, "start": start, "covered": days - len(missing), "complete": not missing, "missing": missing})
    items: dict[str, dict] = {}
    for row in sales:
        if not first <= row["date"] <= end:
            continue
        item = items.setdefault(row["sku"], {"sku": row["sku"], "name": row.get("name") or "", "webcd": row.get("webcd"), "sums": [0] * len(WINDOWS)})
        for n, days in enumerate(WINDOWS):
            if row["date"] >= date_shift(end, 1 - days):
                item["sums"][n] += row["q"]
    out = []
    for item in items.values():
        sums = item.pop("sums")
        item["qty"] = [s if w["complete"] else None for s, w in zip(sums, windows)]
        item["perDay"] = [round(s / w["days"] + 1e-9, 2) if w["complete"] else None for s, w in zip(sums, windows)]
        out.append(item)
    out.sort(key=lambda i: (-(i["qty"][-1] if i["qty"][-1] is not None else max(q or 0 for q in i["qty"])), i["sku"]))
    return {"end": end, "windows": windows, "items": out}


def load(path: Path, end: str) -> dict:
    """SQLite の日別販売から summarize する。DB が無ければ空。"""
    first = date_shift(end, 1 - max(WINDOWS))
    if not path.exists():
        return summarize([], set(), end)
    import alert_store

    with closing(alert_store.open_db(path)) as conn:
        rows = conn.execute(
            "SELECT sale_date, sku, name, webcd, qty FROM sales_daily WHERE sale_date BETWEEN ? AND ?", (first, end)
        ).fetchall()
        covered = {r[0] for r in conn.execute("SELECT sale_date FROM sales_coverage WHERE sale_date BETWEEN ? AND ?", (first, end))}
    covered |= {r[0] for r in rows}  # 取った日を記録する前（第 1 次開発）に保存した日
    sales = [{"date": d, "sku": s, "name": n, "webcd": w, "q": q} for d, s, n, w, q in rows]
    return summarize(sales, covered, end)
