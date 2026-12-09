"""卸在庫チェックの販売管理の読み取り。SELECT だけで、書き込む SQL は持たない。

- 卸在庫: dbo.VO0507在庫出力（「在庫数の出力」と同じビュー。値は 在庫数 − 在庫引当数）
- 対象の商品: dbo.T410商品.定番在庫 = 1（今の定番在庫ファイルと同じ範囲）
- 発注残: dbo.T810在庫.発注残数 − 発注残引当数（倉庫ごと）
- 希望納期: dbo.T621発注明細 の未入荷の明細（仕入完了FLG = 0 かつ 発注数量 > 仕入数量）のいちばん早い日

既存の wholesale_stock.rows_to_stock は NULL を 0 にする（夜間在庫更新用）。ここでは NULL と負数を不明（None）にする。
仕様: docs/卸在庫チェック_仕様.md
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime

from alert_rules import nf, stock_item
from wholesale_stock import _connection_string, redact

# 対象は定番在庫の商品だけにする。今の手作業の定番在庫ファイル（卸の商品マスタの A 列）と同じ範囲で、
# 2026-12-09 にはファイルの 12,500 件がすべて T410商品.定番在庫 = 1（12,504 件）に入っていた。
# ビュー全体（約 22 万件）で照合すると、取り寄せ品などの在庫 0 の商品まで欠品に出る。
STOCK_SQL = """
SELECT v.商品CD, v.WebCD, v.商品名, v.規格, v.仕入先CD, v.仕入先名, v.在庫横浜, v.在庫八尾, v.在庫八尾2, v.在庫西
FROM dbo.VO0507在庫出力 AS v
INNER JOIN dbo.T410商品 AS p ON p.商品CD = v.商品CD
WHERE p.定番在庫 = 1
"""
BACKLOG_SQL = """
SELECT 商品CD, 倉庫CD, 発注残数 - 発注残引当数 AS 発注残
FROM dbo.T810在庫
WHERE 倉庫CD IN (120, 400, 405, 110) AND 商品CD IN ({marks})
"""
DUE_SQL = """
SELECT m.商品CD, h.入倉庫CD, MIN(m.希望納期) AS 最早希望納期
FROM dbo.T621発注明細 AS m
INNER JOIN dbo.T620発注 AS h ON h.発注番号 = m.発注番号
WHERE h.入倉庫CD IN (120, 400, 405, 110)
  AND m.仕入完了FLG = 0
  AND m.発注数量 > m.仕入数量
  AND m.商品CD IN ({marks})
GROUP BY m.商品CD, h.入倉庫CD
"""
# 倉庫CD と、在庫の列（g 横浜、h 八尾、i 八尾2、j 西）の対応
WAREHOUSE_KEYS = {120: "g", 400: "h", 405: "i", 110: "j"}
CHUNK = 1000  # SQL Server のパラメータ上限（2100）より少なく区切る
DUPLICATE_REASON = "WebCD が複数の商品CDにある"


def _qty(value):
    """在庫数。NULL・負数・整数でない値は不明（None）。0 は 0 のまま。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not number.is_integer() or number < 0:
        return None
    return int(number)


def rows_to_alert_stock(rows) -> tuple[dict, dict]:
    """ビューの行を、判定に渡す在庫（WebCD がキー）にする。2 つ目は WebCD ごとの在庫要確認の理由。

    同じ WebCD が複数の商品CDにあるときは、全体を止めずに、その WebCD の在庫を不明にする。
    """
    stock: dict[str, dict] = {}
    issues: dict[str, str] = {}
    for row in rows:
        product_cd, webcd, name, spec, _supplier_cd, supplier, g, h, i, j = row
        code = nf(webcd)
        if not code:
            continue
        if code in stock:
            first = stock[code]
            stock[code] = stock_item(code=code, jan=first["jan"], name=first["name"], spec=first["spec"], supplier=first["supplier"], g=None, h=None, i=None, j=None)
            issues[code] = DUPLICATE_REASON
            continue
        stock[code] = stock_item(
            code=code, jan=nf(product_cd), name=nf(name), spec=nf(spec), supplier=nf(supplier),
            g=_qty(g), h=_qty(h), i=_qty(i), j=_qty(j),
        )
    return stock, issues


def read_stock(cursor) -> tuple[dict, dict]:
    cursor.execute(STOCK_SQL)
    return rows_to_alert_stock(cursor.fetchall())


def read_backlog(cursor, stock: dict, webcds) -> dict:
    """指定した WebCD の発注残と希望納期。add_order_status にそのまま渡せる形にする。

    T810在庫 に行が無い倉庫は入れない（add_order_status が 0 とみなす）。同じ WebCD が複数の商品CDに
    あるものは、在庫が不明なので読まない。
    """
    by_product = {}
    for webcd in sorted(set(webcds)):
        product_cd = (stock.get(webcd) or {}).get("jan")
        if product_cd:
            by_product[product_cd] = webcd
    backlog: dict[str, dict] = {}
    products = sorted(by_product)
    for start in range(0, len(products), CHUNK):
        part = products[start:start + CHUNK]
        marks = ",".join("?" * len(part))
        cursor.execute(BACKLOG_SQL.format(marks=marks), part)
        for product_cd, warehouse, qty in cursor.fetchall():
            entry = backlog.setdefault(by_product[nf(product_cd)], {"qty": {}, "due": {}})
            entry["qty"][WAREHOUSE_KEYS[int(warehouse)]] = _backlog_value(qty)
        cursor.execute(DUE_SQL.format(marks=marks), part)
        for product_cd, warehouse, due in cursor.fetchall():
            if due is None:
                continue
            entry = backlog.setdefault(by_product[nf(product_cd)], {"qty": {}, "due": {}})
            entry["due"][WAREHOUSE_KEYS[int(warehouse)]] = _iso_date(due)
    return backlog


def _backlog_value(value):
    """発注残。NULL と負数は不明として None にする（add_order_status が要確認にする）。"""
    if value is None:
        return None
    number = int(value)
    return number if number >= 0 else None


def _iso_date(value) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


@contextmanager
def connect(config: dict):
    """販売管理への読み取り用の接続。失敗の文言から接続情報を伏せる。"""
    import pyodbc

    try:
        connection = pyodbc.connect(_connection_string(config), timeout=30)
    except Exception as exc:
        raise SystemExit(redact(str(exc), config)) from exc
    try:
        yield connection.cursor()
    except SystemExit:
        raise
    except Exception as exc:
        raise SystemExit(redact(str(exc), config)) from exc
    finally:
        connection.close()
