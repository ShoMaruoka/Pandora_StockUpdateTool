"""カート喪失・利益判定の原価（販売管理から読む。SELECT だけ）。

SKU の決め方（仕様「対象と照合」、2026-12-10 担当者決定）:
- `WebCD` と `WebCDxN` は T410商品.WebCD。原価は 原単価 × N ÷ メーカーの除数
- 出荷単位数が 2 以上の商品は、COST_QUANTITIES に登録した数量を N の代わりに使う（2026-12-16 担当者決定）
- 商品マスタに無い数字の SKU は見積番号（T720見積）。原価は T721見積明細 の区分 1・2・5 の商品行
  （「送料」「送料サービス」の行を除く）を、商品マスタの今の原単価で足す。除数は構成商品ごと
- `/` を含む SKU、どちらにも無い SKU は判定不可
- 税率は 課税区分 → T310税.税率。見積は構成商品の税率がすべて同じときだけ使い、違えば判定不可
- 商品マスタの原単価が 0 の商品: 見積の構成行なら明細の原単価（見積時点）を使う（2026-12-10 担当者決定。
  見積 2020554 は汎用の商品CD 0030000000000 の 1 行で、明細 4,500 円・商品マスタ 0 円）。明細も 0 か、
  見積でない商品（WebCD）なら判定不可
"""
from __future__ import annotations

import re
from decimal import Decimal

D = Decimal
CHUNK = 1000
SKU = re.compile(r"^(\d+)(?:[xX](\d+))?$")
SHIPPING_ITEMS = ("0020000000000", "0011000000000")  # 見積明細の「送料」「送料サービス」
ESTIMATE_KINDS = ("1", "2", "5")

# 原価計算の数量（SKU の完全一致 → 1 販売単位に入っている、原単価の単位の数）。
# 商品マスタの出荷単位数は卸の出荷の単位で、売る数とは限らないため、担当者が決めた値を登録する
# （2026-12-16 担当者決定。docs/PANDORA_HUB_Ver2.1_確認事項.md の H1）。x数字 とは掛け合わせない。
COST_QUANTITIES = {
    "373366": 24,
    "373370": 24,
    "373371": 24,
    "373372": 24,
    "427113": 24,
    "493561": 24,
    "427114x24": 24,
    "494592": 1,
    "530332x4": 4,
}

ITEM_SQL = """
SELECT CAST(p.WebCD AS varchar(20)), p.原単価, p.MAKERCD, t.税率
FROM dbo.T410商品 AS p
LEFT JOIN dbo.T310税 AS t ON t.税CD = p.課税区分
WHERE CAST(p.WebCD AS varchar(20)) IN ({marks})
"""

ESTIMATE_SQL = """
SELECT CAST(m.見積番号 AS varchar(20)), m.商品CD, m.数量, p.原単価, p.MAKERCD, t.税率, m.原単価
FROM dbo.T721見積明細 AS m
LEFT JOIN dbo.T410商品 AS p ON p.商品CD = m.商品CD
LEFT JOIN dbo.T310税 AS t ON t.税CD = p.課税区分
WHERE m.区分 IN ('1', '2', '5')
  AND (m.商品CD IS NULL OR m.商品CD NOT IN ('0020000000000', '0011000000000'))
  AND CAST(m.見積番号 AS varchar(20)) IN ({marks})
ORDER BY m.見積番号, m.行番号
"""


def split_sku(sku: str) -> tuple[str, int] | None:
    """'465370x3' → ('465370', 3)。数字でない・'/' を含む SKU は None。"""
    match = SKU.match((sku or "").strip())
    if not match:
        return None
    count = int(match.group(2) or 1)
    return (match.group(1), count) if count > 0 else None


def _dec(value) -> Decimal | None:
    return None if value is None else D(str(value))


def _query(cursor, sql: str, codes: list[str]) -> list:
    rows = []
    for start in range(0, len(codes), CHUNK):
        part = codes[start:start + CHUNK]
        cursor.execute(sql.format(marks=",".join("?" * len(part))), part)
        rows.extend(cursor.fetchall())
    return rows


def read_costs(cursor, skus) -> dict[str, dict]:
    """SKU → {"kind", "code", "parts": [(原単価, 数量, MAKERCD)], "tax_rate", "reason"}。

    parts と tax_rate は判定に使う形（cart_profit.purchase_amount に渡す）。分からなければ reason に理由を入れる。
    """
    parsed = {sku: split_sku(sku) for sku in sorted(set(skus))}
    codes = sorted({p[0] for p in parsed.values() if p})
    items: dict[str, tuple] = {}
    for webcd, cost, maker, rate in _query(cursor, ITEM_SQL, codes):
        items.setdefault(str(webcd).strip(), (_dec(cost), maker, _dec(rate)))
    rest = [code for code in codes if code not in items]
    estimates: dict[str, list] = {}
    for number, product_cd, qty, cost, maker, rate, line_cost in _query(cursor, ESTIMATE_SQL, rest):
        cost, line_cost = _dec(cost), _dec(line_cost)
        from_line = cost is not None and cost <= 0 and line_cost is not None and line_cost > 0
        estimates.setdefault(str(number).strip(), []).append(
            (line_cost if from_line else cost, int(qty or 0), maker, _dec(rate), product_cd, from_line))

    found: dict[str, dict] = {}
    for sku, part in parsed.items():
        if part is None:
            found[sku] = {"kind": None, "code": None, "parts": [], "tax_rate": None, "reason": "SKU の形が分からない（分割・セット換算要確認）"}
            continue
        code, count = part
        if code in items:
            cost, maker, rate = items[code]
            count = COST_QUANTITIES.get(sku, count)
            reason = "原単価が無い" if cost is None else ("商品マスタの原単価が 0" if cost <= 0 else None)
            found[sku] = {"kind": "商品", "code": code, "parts": [(cost, count, maker)], "tax_rate": rate, "reason": reason, "note": None}
        elif code in estimates:
            lines = estimates[code]
            rates = {line[3] for line in lines}
            reason = None
            zero = [line[4] for line in lines if line[0] is not None and line[0] <= 0]
            if any(line[0] is None for line in lines):
                reason = "構成商品が商品マスタに無い"
            elif zero:
                reason = f"構成商品の原単価が 0（{zero[0]}）"
            elif len(rates) != 1 or None in rates:
                reason = "構成商品の税率が混在"
            found[sku] = {
                "kind": "見積",
                "code": code,
                "parts": [(cost, qty * count, maker) for cost, qty, maker, *_ in lines],
                "tax_rate": next(iter(rates)) if len(rates) == 1 else None,
                "reason": reason,
                "note": next((f"見積明細の原単価を使用（{line[4]}）" for line in lines if line[5]), None),
            }
        else:
            found[sku] = {"kind": None, "code": code, "parts": [], "tax_rate": None, "reason": "商品マスタ・見積に無い"}
    return found
