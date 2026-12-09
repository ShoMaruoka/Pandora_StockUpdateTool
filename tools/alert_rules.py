"""卸在庫・緊急発注チェックの判定。外部へは接続しない。

現行 HTML（docs/卸在庫_緊急発注チェックツール.html）の calculate、addTrends、
addWarehouseChecks を、式・丸め・並び順まで同じに写している。
規則を変えるときは RULE_VERSION を上げ、HTML との突合せの記録を残す。
仕様: docs/卸在庫チェック_仕様.md（規則は docs/卸在庫_緊急発注管理ツール_仕様書.md）

行の項目名は HTML の変数名に合わせている（突合せで比べやすくするため）。
"""
from __future__ import annotations

import math
import re
import unicodedata
from datetime import date, timedelta
from functools import cmp_to_key

RULE_VERSION = "1"
URGENT_DAYS = 5  # 緊急の閾値（日）。HTML では固定
SPECIAL_NAME = re.compile(r"スワレル|アルミワイヤーカート")
SET_SKU = re.compile(r"^(\d+)[xX×](\d+)$")
INF = math.inf


def js_str(value) -> str:
    """JavaScript の String(v ?? "")。Excel の数値セル 123456.0 は "123456" になる。"""
    if value is None:
        return ""
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        if value.is_integer() and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    return str(value)


def nf(value) -> str:
    """HTML の nf と同じ。NFKC にして前後の空白を外す。"""
    return unicodedata.normalize("NFKC", js_str(value)).strip()


def date_shift(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def js_div(a: float, b: float) -> float:
    """JavaScript の割り算。0 で割ると Infinity（0/0 は NaN）になり、例外にしない。"""
    if b == 0:  # ここで割る数（日販）は 0 以上なので、+0 として扱う
        return math.nan if a == 0 or math.isnan(a) else math.copysign(INF, a)
    return a / b


def js_min(*values: float) -> float:
    """Math.min と同じ。NaN が1つでもあれば NaN。"""
    if any(isinstance(v, float) and math.isnan(v) for v in values):
        return math.nan
    return min(values)


def js_round(value):
    """HTML の round。None は空文字。Math.round と同じく .5 は正の方向へ丸める。"""
    if value is None:
        return ""
    if math.isnan(value) or math.isinf(value):
        return value
    return math.floor(value * 100 + 0.5) / 100


def _or_inf(value):
    return INF if value is None else value


def _js_compare(*pairs) -> int:
    """(a, b) の差を順に見て、最初の 0 でも NaN でもない差の符号を返す（JS の a-b||c-d と同じ）。"""
    for a, b in pairs:
        if isinstance(a, str):
            if a != b:
                return -1 if a < b else 1
            continue
        diff = a - b  # Infinity - Infinity は NaN（JS と同じく「同じ」とみなして次へ）
        if diff and not math.isnan(diff):
            return -1 if diff < 0 else 1
    return 0


def stock_item(*, code: str, jan: str, name: str, spec: str, supplier: str, g, h, i, j) -> dict:
    """定番在庫の1商品。倉庫の値は 0 以上の整数か None（不明）。"""
    name = nf(name)
    special = bool(SPECIAL_NAME.search(name))
    used = [g, h, i, j] if special else [g, h]
    return {
        "code": nf(code),
        "jan": nf(jan),
        "name": name,
        "spec": nf(spec),
        "supplier": nf(supplier),
        "g": g,
        "h": h,
        "i": i,
        "j": j,
        "special": special,
        "stock": None if any(v is None for v in used) else sum(used),
    }


def calculate(stock: dict, orders: list[dict], end: str, days: int, urgent: float, target: int) -> dict:
    """HTML の calculate。orders は {sku, name, date(JST の YYYY-MM-DD), q}。"""
    start = date_shift(end, 1 - days)
    groups: dict[str, dict] = {}
    unknown: dict[str, dict] = {}
    rows = qty = matched_qty = 0

    def unmatched(order: dict, reason: str) -> None:
        entry = unknown.get(order["sku"])
        if entry is None:
            entry = {"sku": order["sku"], "name": order["name"], "qty": 0, "reason": reason}
            unknown[order["sku"]] = entry
        entry["qty"] += order["q"]

    for order in orders:
        if order["date"] < start or order["date"] > end:
            continue
        rows += 1
        qty += order["q"]
        code, multiplier = order["sku"], 1
        if code not in stock:
            match = SET_SKU.match(code)
            if match and match.group(1) in stock:
                code, multiplier = match.group(1), int(match.group(2))
            else:
                unmatched(order, "分割・セット換算要確認" if "/" in code else "定番在庫に該当WebCDなし")
                continue
        group = groups.get(code)
        if group is None:
            group = {**stock[code], "units": 0, "ordered": 0, "skus": set()}
            groups[code] = group
        group["units"] += order["q"] * multiplier
        group["ordered"] += order["q"]
        group["skus"].add(order["sku"])
        matched_qty += order["q"]

    every = []
    for group in groups.values():
        daily = group["units"] / days
        known = group["stock"] is not None
        coverage = js_div(group["stock"], daily) if known else None
        needed = math.ceil(group["units"] * target / days)
        row = {
            **{k: v for k, v in group.items() if k != "skus"},
            "daily": daily,
            "coverage": coverage,
            "needed": needed,
            "cap": min(needed, group["stock"]) if known else None,
            "short": max(0, needed - group["stock"]) if known else None,
            "sku": " / ".join(sorted(group["skus"])),
        }
        if not known:
            row["status"] = "在庫要確認"
        elif group["stock"] == 0:
            row["status"] = "欠品"
        elif coverage < urgent:
            row["status"] = "緊急"
        else:
            row["status"] = "対象外"
        every.append(row)

    alerts = sorted(
        (g for g in every if g["status"] in ("欠品", "緊急")),
        key=cmp_to_key(lambda a, b: _js_compare((a["coverage"], b["coverage"]), (b["units"], a["units"]), (a["code"], b["code"]))),
    )
    return {
        "start": start,
        "end": end,
        "rows": rows,
        "qty": qty,
        "matchedQty": matched_qty,
        "all": every,
        "alerts": alerts,
        "unknown": sorted(unknown.values(), key=lambda u: -u["qty"]),
        "invalid": [g for g in every if g["stock"] is None],
    }


def short_window_valid(end: str, min_date: str, max_date: str, today: str) -> bool:
    """直近3日の日販を出してよいか。注文データが3日分そろい、今日を含まないとき。"""
    return date_shift(end, -2) >= min_date and end <= max_date and end < today


def add_trends(result: dict, history: list[dict], day: str, short_result: dict, short_valid: bool) -> None:
    """HTML の addTrends。history は在庫取得日の昇順で、{date, stock: {WebCD: 在庫合計か None}}。"""
    previous = [h for h in history if h["date"] < day and h["date"] >= date_shift(day, -7)][-2:]
    result["stockDate"] = day
    result["prevStockDate"] = previous[-1]["date"] if previous else None
    short = {g["code"]: g["daily"] for g in short_result["all"]}
    for g in result["all"]:
        g["shortDaily"] = (short.get(g["code"]) or 0) if short_valid else None
        g["delta"] = g["decline"] = g["trendCoverage"] = None
        g["reason"] = "卸在庫0" if g["status"] == "欠品" else "販売実績ベース" if g["status"] == "緊急" else ""
        if g["stock"] is not None and previous:
            last = previous[-1]["stock"].get(g["code"])
            if _finite(last):
                g["delta"] = g["stock"] - last
            if len(previous) == 2:
                first = previous[0]
                va, vb = first["stock"].get(g["code"]), previous[1]["stock"].get(g["code"])
                if _finite(va) and _finite(vb) and va > vb > g["stock"]:
                    span = (date.fromisoformat(day) - date.fromisoformat(first["date"])).days
                    if span >= 2:
                        g["decline"] = (va - g["stock"]) / span
                        g["trendCoverage"] = js_div(g["stock"], g["decline"])
                        if g["stock"] > 0 and g["trendCoverage"] < URGENT_DAYS:
                            g["status"] = "緊急"
                            g["reason"] = g["reason"] + "＋卸在庫減少" if g["reason"] else "卸在庫減少"
        if g["shortDaily"] is not None and g["shortDaily"] >= 1.5 * g["daily"] and g["shortDaily"] > g["daily"]:
            g["reason"] += (" ／ " if g["reason"] else "") + "直近3日販売急増"
    # HTML はここで alerts を並べ直すが、add_warehouse_checks がすぐに作り直すので省く。


def add_warehouse_checks(result: dict, share: int) -> None:
    """HTML の addWarehouseChecks。横浜・大阪の想定在庫日数と確認先を足し、抽出行を並べる。"""
    portion = share / 100

    def check(qty, coverage) -> str:
        if qty is None:
            return "要確認"
        if qty == 0:
            return "入荷確認"
        return "発注・確保確認" if coverage < URGENT_DAYS else ""

    for g in result["all"]:
        if g["special"]:
            g["osaka"] = None if g["h"] is None or g["i"] is None else g["h"] + g["i"]
        else:
            g["osaka"] = g["h"]
        g["yokoDays"] = None if g["g"] is None else js_div(g["g"], g["daily"] * portion)
        g["osakaDays"] = None if g["osaka"] is None else js_div(g["osaka"], g["daily"] * (1 - portion))
        g["yokoCheck"] = check(g["g"], g["yokoDays"])
        g["osakaCheck"] = check(g["osaka"], g["osakaDays"])
        parts = [f"{name}：{value}" for name, value in (("横浜", g["yokoCheck"]), ("大阪", g["osakaCheck"])) if value]
        g["warehouseAction"] = " ／ ".join(parts) or "全体在庫を確認"
        if g["status"] == "対象外" and parts:
            g["status"] = "倉庫別緊急"
            g["reason"] = "倉庫別在庫僅少・欠品" + (" ／ " + g["reason"] if g["reason"] else "")

    def priority(g: dict) -> int:
        return 0 if g["status"] == "欠品" else 1 if g["status"] == "緊急" else 2

    def soonest(g: dict) -> float:
        return js_min(_or_inf(g["yokoDays"]), _or_inf(g["osakaDays"]), _or_inf(g["coverage"]), _or_inf(g["trendCoverage"]))

    result["alerts"] = sorted(
        (g for g in result["all"] if g["status"] in ("欠品", "緊急", "倉庫別緊急")),
        key=cmp_to_key(
            lambda a, b: _js_compare(
                (priority(a), priority(b)),
                (soonest(a), soonest(b)),
                (b["units"], a["units"]),
                (a["code"], b["code"]),
            )
        ),
    )
    result["share"] = share


def evaluate(
    stock: dict,
    orders: list[dict],
    *,
    end: str,
    days: int,
    target: int,
    share: int,
    stock_date: str,
    history: list[dict],
    min_date: str,
    max_date: str,
    today: str,
) -> dict:
    """HTML の「発注候補を算出」と同じ順で判定する。min_date と max_date は注文データの最小・最大日。"""
    result = calculate(stock, orders, end, days, URGENT_DAYS, target)
    short_valid = short_window_valid(end, min_date, max_date, today)
    add_trends(result, history, stock_date, calculate(stock, orders, end, 3, URGENT_DAYS, target), short_valid)
    add_warehouse_checks(result, share)
    return result


ORDER_STATUSES = ("要確認", "納期超過", "入荷待ち", "追加発注", "要発注", "在庫内")
ACTION_STATUSES = ("要確認", "納期超過", "追加発注", "要発注")  # 画面の「要対応」に出すもの
LATE_NOTE = "希望納期までに在庫が切れる見込み"


def add_order_status(result: dict, backlog: dict, stock_date: str) -> None:
    """発注状況を足す（この仕様で足す規則。HTML には無い）。判定・並び順・確保上限・不足数は変えない。

    backlog は WebCD ごとの {"qty": {"g": 数, "h": 数, "i": 数, "j": 数}, "due": {"g": "YYYY-MM-DD", ...}}。
    qty は倉庫ごとの発注残の未引当分（T810在庫.発注残数 − 発注残引当数）。キーが無い倉庫は 0、
    None や負数は不明。due は未入荷の発注のいちばん早い希望納期。g 横浜、h 八尾、i 八尾2、j 西。
    """
    for g in result["all"]:
        entry = backlog.get(g["code"]) or {}
        qty = {k: _backlog_qty((entry.get("qty") or {}).get(k, 0)) for k in "ghij"}
        due = entry.get("due") or {}
        used = "ghij" if g["special"] else "gh"
        osaka = "hi" if g["special"] else "h"
        g["backlogYoko"] = qty["g"]
        g["backlogOsaka"] = _sum_or_none(qty[k] for k in osaka)
        g["backlogWest"] = qty["j"] if g["special"] else None
        g["backlog"] = _sum_or_none(qty[k] for k in used)
        g["dueYoko"] = due.get("g")
        g["dueOsaka"] = _earliest(due.get(k) for k in osaka)
        g["dueWest"] = due.get("j") if g["special"] else None
        g["dueDate"] = _earliest(due.get(k) for k in used)
        g["orderNote"] = ""
        if g["stock"] is None or g["backlog"] is None:
            g["shortAfter"] = None
            g["orderStatus"] = "要確認"
            continue
        g["shortAfter"] = max(0, g["needed"] - (g["stock"] + g["backlog"]))
        if g["backlog"] > 0 and g["dueDate"] and g["dueDate"] < stock_date:
            g["orderStatus"] = "納期超過"
        elif g["backlog"] > 0 and g["shortAfter"] == 0:
            g["orderStatus"] = "入荷待ち"
            if g["dueDate"]:
                wait = (date.fromisoformat(g["dueDate"]) - date.fromisoformat(stock_date)).days
                if wait > g["coverage"]:  # 在庫日数（欠品は 0）より後に届く
                    g["orderNote"] = LATE_NOTE
        elif g["backlog"] > 0:
            g["orderStatus"] = "追加発注"
        elif g["short"] > 0:
            g["orderStatus"] = "要発注"
        else:
            g["orderStatus"] = "在庫内"


def order_counts(rows: list[dict]) -> dict:
    """発注状況の件数。order_needed は要発注と追加発注の合計。"""
    def count(*names: str) -> int:
        return sum(1 for g in rows if g.get("orderStatus") in names)

    return {
        "order_needed": count("要発注", "追加発注"),
        "overdue": count("納期超過"),
        "awaiting": count("入荷待ち"),
        "check": count("要確認"),
        "within": count("在庫内"),
    }


def _backlog_qty(value):
    if value is None or isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _sum_or_none(values):
    values = list(values)
    return None if any(v is None for v in values) else sum(values)


def _earliest(values):
    found = [v for v in values if v]
    return min(found) if found else None


def snapshot(stock: dict, result: dict, day: str) -> dict:
    """HTML の snapshot。履歴に残す1日分（全商品の在庫合計と、照合済みの販売実数）。"""
    return {
        "date": day,
        "start": result["start"],
        "end": result["end"],
        "stock": [[code, g["stock"]] for code, g in stock.items()],
        "sales": [[g["code"], g["units"]] for g in result["all"]],
        "alerts": len(result["alerts"]),
    }


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
