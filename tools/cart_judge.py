"""カート喪失・利益判定の朝の処理（Task C6）。卸在庫チェック（wholesale_alert）の最後に呼ぶ。

夜の観測（cart_watch が保存）と前回の正常な観測を比べて喪失案件を更新し（cart_rules）、
喪失中の SKU ごとに利益を試算して最終ジャッジを出す（cart_profit）。原価は販売管理から読む（cart_cost）。
- その日の観測が無い・失敗したときは、前の観測で案件を出したまま全件「判定不可（カート情報が古い）」にする（C20）
- ここで失敗しても、卸在庫の結果は今までどおり出す（呼び出し側が例外を受ける）
仕様: docs/カート喪失・利益判定_仕様.md
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import cart_store
from cart_cost import read_costs
from cart_profit import Settings, match_price, purchase_amount, shipping_cost, simulate
from cart_rules import count_cases, is_new, update_cases

JUDGES = ("変更可", "見送り", "赤字", "補充優先", "判定不可")


def _num(value):
    """JSON 用。整数は int、それ以外は float、不明は None。"""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def _stamp(value):
    return value.isoformat(timespec="seconds") if isinstance(value, datetime) else value


def load(db: Path, today: str) -> dict:
    """夜の観測と、案件の判定に使う前回までの状態を読む。

    朝の判定は営業日だけだが、夜の観測は毎日ある。前の朝にたどり終えた観測日から今日までの観測を、
    古い順に 1 日ずつたどる（休業日・朝の処理が動かなかった日に失った商品を取りこぼさないため。2026-12-11）。
    たどり終えた日もたどり直す（同じ日の再実行と、夜の取得を流し直した日のため。同じ観測を 2 回当てても結果は変わらない）。
    """
    watch = cart_store.load_watch(db, today)
    stale = watch is None
    if stale:
        day = cart_store.latest_obs_date(db, today)
        watch = cart_store.load_watch(db, day) if day else None
    through = cart_store.judged_through(db)
    start = through or cart_store.latest_obs_date(db, today)
    days = cart_store.obs_days(db, start, today) if start and start <= today else []
    return {
        "watch": watch,
        "stale": stale,
        "last_run": cart_store.last_run(db),
        "days": [(day, at, cart_store.load_states(db, day)) for day, at in days],
        "last_normal": cart_store.last_normal(db, days[0][0] if days else today),
        "open_cases": cart_store.load_open_cases(db),
        "since": cart_store.judged_through(db, before=today),
        "through": days[-1][0] if days else through,
    }


def update(loaded: dict, now: datetime) -> tuple[dict, list]:
    """観測日を 1 日ずつたどって、案件を作る・続ける・解消する。今朝の観測が無ければ、最後に全案件を「情報更新不可」にする。"""
    cases, resolved = loaded["open_cases"], []
    normal = dict(loaded["last_normal"])
    for day, at, states in loaded["days"]:
        cases, done = update_cases(cases, normal, states, at)
        resolved += done
        normal.update({asin: {"state": state, "at": day} for asin, state in states.items() if state != "UNKNOWN"})
    if loaded["stale"]:
        cases, done = update_cases(cases, normal, {}, now)
        resolved += done
    return cases, resolved


def case_listings(cases: dict, watch: dict | None) -> list[dict]:
    """喪失案件の ASIN に結びつく自社 SKU（出品レポートの行）。"""
    if watch is None:
        return []
    return [row for row in watch["listings"] if row["asin"] in cases]


def build_rows(cases: dict, loaded: dict, costs: dict, settings: Settings, today: str) -> list[dict]:
    watch = loaded["watch"]
    rows = []
    for listing in case_listings(cases, watch):
        case = cases[listing["asin"]]
        state = watch["states"].get(listing["asin"]) or {"state": "UNKNOWN", "featured": None, "other_share": None}
        featured = state.get("featured") or {}
        cart_price = match_price(featured.get("price"), featured.get("shipping"), listing.get("own_shipping"))
        cost = costs.get(listing["sku"]) or {"parts": [], "tax_rate": None, "reason": "原価を読めていない"}
        purchase = purchase_amount(cost["parts"]) if not cost.get("reason") else None
        fee_entry = watch["fees"].get(listing["sku"]) or {}
        fee = fee_entry.get("fee") if cart_price is not None and fee_entry.get("price") == cart_price else None
        points = listing.get("own_points") if listing.get("own_points") is not None else listing.get("points")
        stale = loaded["stale"] or state["state"] == "UNKNOWN" or case.get("stale")
        values = {
            "cart_price": cart_price,
            "tax_rate": cost.get("tax_rate"),
            "purchase": purchase,
            "shipping": shipping_cost(purchase, listing.get("shipping_kind")),
            "fee": fee,
            "points": points,
            "amazon_quantity": listing.get("quantity"),
            "buyable": listing.get("status") == "Active",
            "own_price": listing.get("price"),
            "stale": stale,
        }
        result = simulate(values, settings)
        reasons = list(result["reasons"])
        if cost.get("reason") and "原価" in reasons:
            reasons[reasons.index("原価")] = f"原価（{cost['reason']}）"
        rows.append({
            "asin": listing["asin"],
            "sku": listing["sku"],
            "name": listing.get("name"),
            "kind": cost.get("kind"),
            "code": cost.get("code"),
            "isNew": is_new(case, date.fromisoformat(today), loaded.get("since")),
            "firstSeen": _stamp(case["first_seen"]),
            "lastWon": _stamp(case.get("last_won")),
            "state": state["state"],
            "stale": bool(stale),
            "otherShare": _num(state.get("other_share")),
            "cartSeller": featured.get("seller_id"),
            "cartFulfillment": featured.get("fulfillment"),
            "cartListPrice": _num(featured.get("price")),
            "cartShipping": _num(featured.get("shipping")),
            "cartPrice": _num(cart_price),
            "ownPrice": _num(listing.get("price")),
            "ownShipping": _num(listing.get("own_shipping")),
            "quantity": listing.get("quantity"),
            "shippingKind": listing.get("shipping_kind"),
            "taxRate": _num(values["tax_rate"]),
            "purchase": _num(purchase),
            "shippingCost": _num(values["shipping"]),
            "fee": _num(fee),
            "points": _num(points),
            "sales": _num(result["sales"]),
            "cost": _num(result["cost"]),
            "profit": _num(result["profit"]),
            "rate": _num(result["rate"]),
            "required": _num(result["required"]),
            "diff": _num(result["diff"]),
            "minPrice": result["min_price"],
            "judge": result["judge"],
            "reasons": reasons,
            "notes": result["notes"] + ([cost["note"]] if cost.get("note") else []),
        })
    rows.sort(key=lambda r: (not r["isNew"], JUDGES.index(r["judge"]), r["asin"], r["sku"]))
    return rows


def summary(cases: dict, resolved: list, rows: list[dict], loaded: dict, settings: Settings, today: str) -> dict:
    watch, last_run = loaded["watch"], loaded["last_run"] or {}
    counts = count_cases(cases, date.fromisoformat(today), loaded.get("since"))
    # 前の朝の後に解消した数。同じ日の再実行でも変わらないよう、保存済みの分と合わせる
    ids = cart_store.resolved_since(loaded["db"], loaded.get("since")) if loaded.get("db") else set()
    counts["resolved"] = len(ids | {c["case_id"] for c in resolved if c.get("case_id")}) + sum(1 for c in resolved if not c.get("case_id"))
    counts["judges"] = dict(Counter(row["judge"] for row in rows))
    states = Counter((s["state"] for s in watch["states"].values())) if watch else Counter()
    return {
        "status": "stale" if loaded["stale"] else ("partial" if (watch or {}).get("run", {}).get("status") == "一部失敗" else "ok"),
        "obsDate": watch["run"]["obs_date"] if watch else None,
        "fetchedAt": watch["run"]["finished_at"] if watch else None,
        "lastRun": {k: last_run.get(k) for k in ("obs_date", "status", "error", "finished_at")} if last_run else None,
        "watched": {"asins": len(watch["states"]) if watch else 0, "states": dict(states)},
        "settings": {"rate": _num(settings.rate), "amount": _num(settings.amount)},
        "counts": counts,
        "rows": rows,
    }


def morning(db: Path, cursor, *, today: str, now: datetime, settings: Settings, save: bool) -> dict:
    """朝の処理の全体。save=False（--dry-run）なら案件・結果を保存しない。"""
    loaded = load(db, today)
    loaded["db"] = db
    cases, resolved = update(loaded, now)
    skus = [row["sku"] for row in case_listings(cases, loaded["watch"])]
    costs = read_costs(cursor, skus) if skus else {}
    rows = build_rows(cases, loaded, costs, settings, today)
    if save:
        cart_store.save_cases(db, today=today, open_cases=cases, resolved=resolved, results=rows,
                              through=loaded["through"], judged_at=now.isoformat(timespec="seconds"))
    return summary(cases, resolved, rows, loaded, settings, today)


def message(cart: dict | None) -> str:
    """Chatwork の 1 行。"""
    if not cart:
        return ""
    if cart.get("status") == "error":
        return f"カート喪失: 判定できませんでした（{cart.get('error')}）"
    c = cart["counts"]
    head = f"カート喪失 未対応 {c['new'] + c['continued']}（新規 {c['new']}／継続 {c['continued']}）"
    judges = c.get("judges") or {}
    head += "：" + "／".join(f"{j} {judges.get(j, 0)}" for j in JUDGES)
    if cart["status"] == "stale":
        last = (cart.get("lastRun") or {}).get("obs_date") or "なし"
        head += f"（今朝のカート情報を更新できませんでした。観測 {cart.get('obsDate') or 'なし'}、最後の実行 {last}）"
    elif cart["status"] == "partial":
        head += "（夜の取得が一部失敗。取れなかった商品は判定不可）"
    return head
