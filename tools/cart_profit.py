"""カート喪失・利益判定の利益計算（Task C2）。Amazon・DB は知らない。

仕様: docs/カート喪失・利益判定_仕様.md「利益の試算」、元の要件は v2.0 第21章。
- 金額はすべて Decimal。判定は丸める前の値で行い、表示用に金額は円、利益率は小数 2 桁に丸める。
- 不明な値（None）は 0 にせず、判定不可の理由に出す。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

D = Decimal
HUNDRED = D(100)

# 担当者決定 2026-12-10: アロン化成（806）とパナソニック エイジフリー（1012）だけ ÷0.958
SPECIAL_MAKERS = frozenset({806, 1012})
SPECIAL_DIVISOR = D("0.958")
DEFAULT_DIVISOR = D("0.95")
FREE_SHIPPING_PURCHASE = D(10000)
SHIPPING = {"メール便": D(200), "宅配便": D(500)}

REQUIRED = (
    ("cart_price", "カート価格"),
    ("tax_rate", "税率"),
    ("purchase", "原価"),
    ("shipping", "送料"),
    ("fee", "手数料"),
    ("points", "ポイント"),
    ("amazon_quantity", "出品在庫"),
)
MONEY = ("cart_price", "tax_rate", "purchase", "shipping", "fee", "points")


@dataclass(frozen=True)
class Settings:
    """最低利益率 r（%）と最低利益額 m（円）。"""

    rate: Decimal = field(default=D(5))
    amount: Decimal = field(default=D(300))

    def __post_init__(self) -> None:
        if not (D(0) <= self.rate < HUNDRED):
            raise ValueError("最低利益率は 0 以上 100 未満")
        if self.amount < 0 or self.amount != self.amount.to_integral_value():
            raise ValueError("最低利益額は 0 以上の整数")


def divisor(maker_cd: int | None) -> Decimal:
    return SPECIAL_DIVISOR if maker_cd in SPECIAL_MAKERS else DEFAULT_DIVISOR


def purchase_amount(parts: list[tuple[Decimal | None, int, int | None]]) -> Decimal | None:
    """仕入額 = Σ(原単価 × 数量 ÷ メーカーの除数)。構成商品の原価が 1 つでも無ければ None。"""
    if not parts:
        return None
    total = D(0)
    for cost, quantity, maker_cd in parts:
        if cost is None:
            return None
        total += D(cost) * quantity / divisor(maker_cd)
    return total


def shipping_cost(purchase: Decimal | None, kind: str | None) -> Decimal | None:
    """自社負担の送料（税抜）。仕入額 1 万円以上は 0、メール便 200、宅配便 500。"""
    if purchase is None:
        return None
    if purchase >= FREE_SHIPPING_PURCHASE:
        return D(0)
    return SHIPPING.get(kind or "")


def match_price(cart_price: Decimal | None, cart_shipping: Decimal | None, own_shipping: Decimal | None) -> Decimal | None:
    """購入者の総支払額がカートと同じになる自社の商品価格。"""
    if cart_price is None or cart_shipping is None or own_shipping is None:
        return None
    return cart_price + cart_shipping - own_shipping


def _sales(price: Decimal, tax_rate: Decimal) -> Decimal:
    return price / (1 + tax_rate / HUNDRED)


def passes(price: int | Decimal, fixed: Decimal, fee_rate: Decimal, tax_rate: Decimal, settings: Settings) -> bool:
    """比例費用率モデルで、価格 price が最低利益率・最低利益額の両方を満たすか。"""
    price = D(price)
    sales = _sales(price, tax_rate)
    if sales <= 0:
        return False
    profit = sales - fee_rate * price - fixed
    return profit >= settings.amount and profit >= sales * settings.rate / HUNDRED


def min_price(fixed: Decimal, fee_rate: Decimal, tax_rate: Decimal, settings: Settings) -> int | None:
    """最低販売価格（税込、1 円単位）。確保できなければ None。

    fixed: 価格で変わらない費用（仕入・送料・ポイント、税抜）。fee_rate: 手数料 ÷ 税込価格。
    """
    unit = 1 / (1 + tax_rate / HUNDRED)
    by_rate = unit - fee_rate - settings.rate / HUNDRED * unit
    by_amount = unit - fee_rate
    if by_rate <= 0 or by_amount <= 0:
        return None
    candidate = max(1, math.ceil(max(fixed / by_rate, (fixed + settings.amount) / by_amount)))
    for _ in range(5):
        if passes(candidate, fixed, fee_rate, tax_rate, settings):
            break
        candidate += 1
    else:
        return None
    while candidate > 1 and passes(candidate - 1, fixed, fee_rate, tax_rate, settings):
        candidate -= 1
    return candidate


def _yen(value: Decimal | None) -> Decimal | None:
    return None if value is None else value.quantize(D(1), rounding=ROUND_HALF_UP)


def simulate(values: dict, settings: Settings) -> dict:
    """1 販売単位の利益試算と最終ジャッジ。

    values: cart_price（自社の総支払額を合わせた税込価格）、tax_rate（%）、purchase（仕入額、税抜）、
    shipping（自社負担送料、税抜）、fee（cart_price での手数料見積、税抜）、points（付与額、税込）、
    amazon_quantity、buyable、own_price（今の自社価格、税込）、stale（カート情報が古い）。
    """
    reasons = [label for key, label in REQUIRED if values.get(key) is None]
    if values.get("stale"):
        reasons.append("カート情報が古い")
    notes = []
    quantity = values.get("amazon_quantity")
    if quantity == 0:
        notes.append("補充優先")
    if values.get("buyable") is False:
        notes.append("出品状態確認")
    own, cart = values.get("own_price"), values.get("cart_price")
    if own is not None and cart is not None and own <= cart:
        notes.append("価格以外の要因を確認")

    result = {"sales": None, "cost": None, "profit": None, "rate": None, "required": None,
              "diff": None, "min_price": None}
    exact = None
    if all(values.get(key) is not None for key in MONEY):
        price, tax = D(cart), D(values["tax_rate"])
        sales = _sales(price, tax)
        if sales <= 0:
            reasons.append("売上が 0 以下")
        else:
            points = D(values["points"]) / (1 + tax / HUNDRED)
            fixed = D(values["purchase"]) + D(values["shipping"]) + points
            cost = fixed + D(values["fee"])
            profit = sales - cost
            required = max(sales * settings.rate / HUNDRED, settings.amount)
            exact = {"profit": profit, "rate": profit / sales * HUNDRED}
            fee_rate = D(values["fee"]) / price
            result.update(
                sales=_yen(sales),
                cost=_yen(cost),
                profit=_yen(profit),
                rate=exact["rate"].quantize(D("0.01"), rounding=ROUND_HALF_UP),
                required=_yen(required),
                diff=_yen(profit - required),
                min_price=min_price(fixed, fee_rate, tax, settings),
            )

    if reasons:
        judge = "判定不可"
    elif quantity == 0 or values.get("buyable") is False:
        judge = "補充優先"
    elif exact["profit"] < 0:
        judge = "赤字"
    elif exact["profit"] >= settings.amount and exact["rate"] >= settings.rate:
        judge = "変更可"
    else:
        judge = "見送り"
    result.update(judge=judge, reasons=reasons, notes=notes)
    return result
