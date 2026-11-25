"""Amazon 出荷通知のための基幹（販売管理）の読み取り。SELECT だけを使い、書き込み SQL は持たない。

仕様: docs/Amazon出荷通知_仕様.md「対象の送り状」「荷物に入れる明細」
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from ship_rules import BaseLine

CUSTOMER_CD = 300
IN_CHUNK = 500  # IN 句に並べる受注番号の上限（SQL Server の引数は 2100 まで）

TARGETS_SQL = """
SELECT t.ID, t.受注番号, o.備考, t.運送便CD, c.運送便名, t.伝票番号, t.出荷日, t.更新時間, t.区分, t.仕入先CD, o.運送便CD
FROM dbo.T940運送便伝票 t
JOIN dbo.T610受注 o ON o.受注番号 = t.受注番号
LEFT JOIN dbo.T220運送便 c ON c.運送便CD = t.運送便CD
WHERE o.得意先CD = ? AND o.備考 LIKE 'a-%' AND t.更新時間 >= ?
ORDER BY t.ID
"""
TARGET_KEYS = ("id", "order_no", "remark", "carrier_cd", "carrier_name", "tracking", "ship_date", "updated", "kubun", "supplier_cd", "order_carrier_cd")

WAREHOUSES_SQL = "SELECT 倉庫CD FROM dbo.T250倉庫"

PLANNED_WAREHOUSE_SQL = """
SELECT 受注番号, 倉庫CD, SUM(数量)
FROM dbo.T820引当
WHERE 受注番号 IN ({marks})
GROUP BY 受注番号, 倉庫CD
"""
PLANNED_DIRECT_SQL = """
SELECT DISTINCT 受注番号, 仕入先CD
FROM dbo.T620発注
WHERE 直送得意先CD IS NOT NULL AND 受注番号 IN ({marks})
"""

WAREHOUSE_LINES_SQL = """
SELECT h.倉庫CD, h.行番号, h.商品CD, h.出荷数量, p.WebCD
FROM dbo.T820引当 h
LEFT JOIN dbo.T410商品 p ON p.商品CD = h.商品CD
WHERE h.受注番号 = ?
ORDER BY h.倉庫CD, h.行番号
"""
DIRECT_LINES_SQL = """
SELECT o.仕入先CD, d.受注行番号, d.商品CD, d.発注数量, p.WebCD
FROM dbo.T620発注 o
JOIN dbo.T621発注明細 d ON d.発注番号 = o.発注番号
LEFT JOIN dbo.T410商品 p ON p.商品CD = d.商品CD
WHERE o.受注番号 = ? AND o.直送得意先CD IS NOT NULL
ORDER BY o.仕入先CD, d.受注行番号
"""


def read_targets(cursor, since: datetime) -> list[dict]:
    """得意先CD 300、備考が a- で始まる受注の送り状のうち、更新時間が since 以降のもの。"""
    cursor.execute(TARGETS_SQL, CUSTOMER_CD, since)
    return [dict(zip(TARGET_KEYS, row)) for row in cursor.fetchall()]


def read_warehouse_codes(cursor) -> set[int]:
    cursor.execute(WAREHOUSES_SQL)
    return {int(row[0]) for row in cursor.fetchall()}


EXISTING_SQL = "SELECT ID FROM dbo.T940運送便伝票 WHERE ID IN ({marks})"


def read_existing_ids(cursor, ids) -> set[int]:
    """指定した T940 の ID のうち、今も基幹にあるもの（送った後の入れ直しを見つけるため）。"""
    wanted = list(dict.fromkeys(int(i) for i in ids))
    found: set[int] = set()
    for start in range(0, len(wanted), IN_CHUNK):
        chunk = wanted[start:start + IN_CHUNK]
        cursor.execute(EXISTING_SQL.format(marks=",".join("?" * len(chunk))), *chunk)
        found |= {int(row[0]) for row in cursor.fetchall()}
    return found


def read_planned_sources(cursor, order_nos) -> dict:
    """受注番号ごとの、予定している出荷元（引当の数量 1 以上の倉庫と、直送の発注の仕入先）。"""
    orders = list(dict.fromkeys(order_nos))
    sources = {order: set() for order in orders}
    for start in range(0, len(orders), IN_CHUNK):
        chunk = orders[start:start + IN_CHUNK]
        marks = ",".join("?" * len(chunk))
        cursor.execute(PLANNED_WAREHOUSE_SQL.format(marks=marks), *chunk)
        for order, warehouse, quantity in cursor.fetchall():
            if int(quantity or 0) >= 1:
                sources[order].add(("warehouse", int(warehouse)))
        cursor.execute(PLANNED_DIRECT_SQL.format(marks=marks), *chunk)
        for order, supplier in cursor.fetchall():
            sources[order].add(("direct", int(supplier)))
    return sources


def read_source_lines(cursor, order_no) -> dict:
    """混在の注文の、出荷元ごとの基幹の明細。倉庫は T820引当の出荷数量、直送は T621発注明細の発注数量。"""
    lines = defaultdict(list)
    cursor.execute(WAREHOUSE_LINES_SQL, order_no)
    for warehouse, line_no, product, quantity, webcd in cursor.fetchall():
        lines[("warehouse", int(warehouse))].append(BaseLine(int(line_no), product, _webcd(webcd), int(quantity or 0)))
    cursor.execute(DIRECT_LINES_SQL, order_no)
    for supplier, line_no, product, quantity, webcd in cursor.fetchall():
        lines[("direct", int(supplier))].append(BaseLine(int(line_no or 0), product, _webcd(webcd), int(quantity or 0)))
    return dict(lines)


def connect(config: dict):
    """読み取り専用で基幹へつなぐ。"""
    import pyodbc

    from wholesale_stock import _connection_string

    connection = pyodbc.connect(_connection_string(config), timeout=30, readonly=True)
    return connection


def _webcd(value) -> str | None:
    """T410商品.WebCD（int）を、出品者SKU と同じ6桁の文字列にする。"""
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    return text.zfill(6) if text.isdigit() else text
