"""ネコポスの受注の引当倉庫を確かめる。SELECT だけを使う。

注残取込（logiless_mall_import）で SO9610 が受注を作った直後に、その回で作られた受注のうち
運送便がネコポス（運送便CD=4）のものを見て、横浜倉庫（120）・大阪第１倉庫（400）以外に引き当てた明細があれば、
取込結果の警告（区分「ネコポス倉庫」）にする（2026-12-10 担当者の要望。ネコポスはこの 2 倉庫からしか出さないため）。
- 条件は倉庫だけで決める。この 2 倉庫の発注残の引当は警告しない
- どこにも引き当たらなかった明細（欠品）は、SO9610 の「引当」の警告に任せる
"""
from __future__ import annotations

NEKOPOS_CARRIER = 4  # T610受注.運送便CD（SO9610 は配送方法にネコポスを含むと 4 にする）
ALLOWED_WAREHOUSES = (120, 400)  # 横浜倉庫・大阪第１倉庫
CATEGORY = "ネコポス倉庫"
IN_CHUNK = 500  # IN 句に並べる数の上限（SQL Server の引数は 2100 まで）

OFF_WAREHOUSE_SQL = """
SELECT H.受注番号, H.行番号, C.WebCD, H.倉庫CD, W.倉庫名, H.引当区分, H.数量
FROM dbo.T610受注 O
INNER JOIN dbo.T820引当 H ON H.受注番号 = O.受注番号
LEFT JOIN dbo.T410商品 C ON C.商品CD = H.商品CD
LEFT JOIN dbo.T250倉庫 W ON W.倉庫CD = H.倉庫CD
WHERE O.運送便CD = ?
  AND H.倉庫CD NOT IN ({allowed})
  AND O.受注番号 IN ({marks})
ORDER BY H.受注番号, H.行番号, H.表示番号
"""


def check(cursor, successes: list[dict]) -> list[dict]:
    """取込結果の成功の行（受注番号・注文番号）を受け取り、警告の行（区分・受注番号・注文番号・明細番号・WebCD・内容）を返す。"""
    codes = {str(row["受注番号"]).strip(): str(row.get("注文番号") or "") for row in successes if str(row.get("受注番号") or "").strip().isdigit()}
    numbers = [int(number) for number in codes]
    found = []
    for start in range(0, len(numbers), IN_CHUNK):
        chunk = numbers[start:start + IN_CHUNK]
        sql = OFF_WAREHOUSE_SQL.format(allowed=", ".join(str(code) for code in ALLOWED_WAREHOUSES), marks=",".join("?" * len(chunk)))
        cursor.execute(sql, NEKOPOS_CARRIER, *chunk)
        found.extend(cursor.fetchall())
    return [_warning(row, codes) for row in found]


def _warning(row, codes: dict[str, str]) -> dict:
    order_no, line_no, web_cd, warehouse_cd, warehouse_name, kind, quantity = row
    name = str(warehouse_name or "").strip().replace(",", "、")
    how = "発注残で " if int(kind or 0) == 2 else ""
    return {
        "区分": CATEGORY,
        "受注番号": str(order_no),
        "注文番号": codes.get(str(order_no), ""),
        "明細番号": str(line_no),
        "WebCD": "" if web_cd is None else str(web_cd),
        "内容": f"ネコポスの受注が {name}（{warehouse_cd}）に {how}{quantity} 個引き当てています（横浜倉庫・大阪第１倉庫以外）。",
    }


def failure_row(exc: BaseException) -> dict:
    """確かめられなかったとき。取込は成功しているので止めず、警告として知らせる。"""
    return {
        "区分": CATEGORY,
        "受注番号": "",
        "注文番号": "-",
        "明細番号": "",
        "WebCD": "",
        "内容": f"ネコポスの受注の引当倉庫を確かめられませんでした（{type(exc).__name__}）。基幹で引当を見てください。",
    }
