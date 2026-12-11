"""カート状態と喪失案件（Task C3）。Amazon・DB は知らない。

仕様: docs/カート喪失・利益判定_仕様.md「カート状態と喪失案件」、元の要件は v2.0 第20章。
- 状態は WON / LOST / NO_FEATURED / UNKNOWN。取れない・分からないは UNKNOWN で、喪失にしない。
- 購入者区分ごとにおすすめ出品が分かれるときは、他社の区分の閲覧割合の合計が 50% 以上なら LOST（担当者決定 2026-12-10）。
- 案件は ASIN ごと。利益は SKU ごと（cart_profit）。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

D = Decimal
CONDITION = "New"
LOST_SHARE = D(50)
UNKNOWN = {"state": "UNKNOWN", "other_share": None, "featured": None}


def _amount(value: dict | None) -> Decimal | None:
    if not isinstance(value, dict) or value.get("amount") is None:
        return None
    return D(str(value["amount"]))


def _offer(item: dict, share: Decimal) -> dict:
    options = item.get("shippingOptions") or []
    shipping = next((o for o in options if o.get("shippingOptionType") == "DEFAULT"), options[0] if options else None)
    return {
        "seller_id": item.get("sellerId"),
        "price": _amount(item.get("listingPrice")),
        "shipping": _amount((shipping or {}).get("price")) if shipping else None,
        "points": _amount((item.get("points") or {}).get("pointsMonetaryValue")) if item.get("points") else D(0),
        "fulfillment": item.get("fulfillmentType"),
        "share": share,
    }


def cart_state(response: dict | None, my_seller_id: str) -> dict:
    """getCompetitiveSummary の 1 ASIN 分の応答から、カート状態を決める。"""
    if not isinstance(response, dict) or (response.get("status") or {}).get("statusCode") != 200:
        return dict(UNKNOWN)
    body = response.get("body") or {}
    if body.get("errors") or "featuredBuyingOptions" not in body:
        return dict(UNKNOWN)
    offers = [
        item
        for option in body.get("featuredBuyingOptions") or []
        if option.get("buyingOptionType") == CONDITION
        for item in option.get("segmentedFeaturedOffers") or []
    ]
    if not offers:
        return {"state": "NO_FEATURED", "other_share": None, "featured": None}

    shares: list[tuple[dict, Decimal]] = []
    for item in offers:
        segments = item.get("featuredOfferSegments") or []
        weights = [(s.get("segmentDetails") or {}).get("glanceViewWeightPercentage") for s in segments]
        if not item.get("sellerId") or not weights or any(w is None for w in weights):
            return dict(UNKNOWN)
        shares.append((item, sum((D(str(w)) for w in weights), D(0))))
    total = sum((share for _, share in shares), D(0))
    if total <= 0:
        return dict(UNKNOWN)

    other = sum((share for item, share in shares if item["sellerId"] != my_seller_id), D(0))
    other_share = (other / total * 100).normalize()
    if other_share == 0:
        other_share = D(0)
    state = "LOST" if other_share >= LOST_SHARE else "WON"
    mine = state == "WON"
    candidates = [(item, share) for item, share in shares if (item["sellerId"] == my_seller_id) == mine]
    item, share = max(candidates, key=lambda pair: pair[1])  # 同じ割合なら先に返ったもの
    return {"state": state, "other_share": other_share, "featured": _offer(item, (share / total * 100).normalize())}


def update_cases(
    cases: dict[str, dict],
    last_normal: dict[str, dict],
    observed: dict[str, str],
    now: datetime,
) -> tuple[dict[str, dict], list[dict]]:
    """喪失案件を作る・続ける・解消する。

    cases: ASIN → 未解決の案件。last_normal: ASIN → 今回より前の最後の正常な観測 {"state", "at"}（UNKNOWN は除く）。
    observed: ASIN → 今回の状態（無い ASIN は UNKNOWN）。戻り値は（未解決の案件, 今回解消した案件）。
    """
    open_cases: dict[str, dict] = {}
    resolved: list[dict] = []
    for asin in sorted(set(cases) | set(observed)):
        state = observed.get(asin, "UNKNOWN")
        case = dict(cases[asin]) if asin in cases else None
        if case is not None:
            if state == "WON":
                case.update(resolved_at=now, state=state, stale=False)
                resolved.append(case)
                continue
            if state == "UNKNOWN":
                case["stale"] = True
            else:
                case.update(state=state, last_seen=now, stale=False)
            open_cases[asin] = case
            continue
        previous = last_normal.get(asin)
        if state in ("LOST", "NO_FEATURED") and previous and previous.get("state") == "WON":
            open_cases[asin] = {
                "asin": asin,
                "first_seen": now,
                "last_won": previous.get("at"),
                "last_seen": now,
                "state": state,
                "stale": False,
                "resolved_at": None,
            }
    return open_cases, resolved


def is_new(case: dict, today: date, since: str | None = None) -> bool:
    """新規か。since（前回の朝にたどり終えた観測日）があれば、それより後の観測で失ったもの。
    無ければ今日初めて確認したもの。どちらも同日の再実行では変わらない。"""
    first = case["first_seen"]
    if not isinstance(first, datetime):
        return False
    if since:
        return first.date().isoformat() > since
    return first.date() == today


def count_cases(cases: dict[str, dict], today: date, since: str | None = None) -> dict[str, int]:
    """未解決の案件の件数（新規の決め方は is_new）。"""
    new = sum(1 for case in cases.values() if is_new(case, today, since))
    stale = sum(1 for case in cases.values() if case.get("stale"))
    return {"new": new, "continued": len(cases) - new, "stale": stale}


def group_skus(listings: list[dict]) -> dict[str, list[str]]:
    """ASIN → 自社 SKU（出品レポートの順）。ASIN の無い SKU は入れない。"""
    groups: dict[str, list[str]] = {}
    for row in listings:
        asin = (row.get("asin") or "").strip()
        if asin:
            groups.setdefault(asin, []).append(row["sku"])
    return groups
