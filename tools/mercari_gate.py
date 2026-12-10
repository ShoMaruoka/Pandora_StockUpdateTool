"""メルカリの SKU 一覧と在庫計算から、メルカリへ送るかどうかを決める。外部には接続しない。"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from amazon_gate import DROP_PERCENT, HOLD_MIN_PREVIOUS
from engine import calc, parse_sku

# メルカリShops の在庫数の上限。超える数は送る前に丸める（超えると BAD_USER_INPUT で理由が分からない）。
MAX_STOCK = 9999


@dataclass
class MercariRun:
    action: str
    listed: int
    sent: int
    skipped: int
    reason: str
    updates: list = field(default_factory=list)
    held: list = field(default_factory=list)
    unchanged: list = field(default_factory=list)  # 今の数と同じで送らない SKU
    duplicated: list = field(default_factory=list)  # 同じ商品管理コードが複数の SKU にある


def planned_quantity(sku: str, master: dict, quotes: dict) -> dict | None:
    """1 SKU の新しい数量と、監査に残す WebCD。決まらないときは None。急減では止めない。"""
    parsed = parse_sku(sku)
    if parsed.operation == "quote":
        found = quotes.get(sku)
        if found is None:
            return None
        quantity, webcd = int(found["quantity"]), str(found["webcd"])
    else:
        quantity, _status, _info = calc(parsed, master)
        if quantity is None:
            return None
        webcd = parsed.webcd or ""
    return {"quantity": min(MAX_STOCK, max(0, int(quantity))), "webcd": webcd}


def target_variants(variants: list[dict]) -> list[dict]:
    """商品管理コードが空の SKU は対象にしない。"""
    return [row for row in variants if str(row.get("sku") or "").strip()]


def decide(variants: list[dict], master: dict, quotes: dict | None = None) -> MercariRun:
    quotes = quotes or {}
    rows = target_variants(variants)
    counts = Counter(str(row["sku"]).strip() for row in rows)
    duplicated = sorted(sku for sku, count in counts.items() if count > 1)
    updates = []
    held = []
    unchanged = []
    skipped = 0
    for row in rows:
        sku = str(row["sku"]).strip()
        if sku in duplicated:
            continue
        planned = planned_quantity(sku, master, quotes)
        if planned is None:
            skipped += 1
            continue
        old = int(row.get("stock") or 0)
        new = planned["quantity"]
        item = {"sku": sku, "quantity": new}
        if new == old:
            unchanged.append(sku)
        elif old >= HOLD_MIN_PREVIOUS and (old - new) * 100 >= old * DROP_PERCENT:
            held.append(item)
        else:
            updates.append(item)
    reason = f"急減 {len(held)}件" if held else ""
    return MercariRun("sent", len(rows), len(updates), skipped, reason, updates, held, unchanged, duplicated)
