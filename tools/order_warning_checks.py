"""注残の警告一覧のために、基幹から足りない情報を読む。SELECT だけを使う（docs/注残警告一覧_仕様.md「追加要望（No.57）」）。

注残取込（logiless_mall_import）が、取り込みに成功した回だけ呼ぶ。
- add_suppliers: 区分「引当」の行に、仕入先・当日出荷受付時間・不足数を足す（発注の目安）
- incoming: その回で作られた受注のうち、入荷予定（発注残）に引き当たった明細を、区分「入荷予定」の行にする。
  一覧にだけ出し、Chatwork には出さない（2026-12-22 決定）
- resolved: 未処理の警告のうち、基幹で原因が解消したものを理由つきで返す（自動の消し込み）
お届け先・ご依頼主の列は読まない。
"""
from __future__ import annotations

from datetime import timedelta

from logiless_tw230 import DONE, EXISTS, read_states
from nekopos_warehouse import CATEGORY as NEKOPOS_CATEGORY
from nekopos_warehouse import IN_CHUNK, check as nekopos_check

SHORTAGE_CATEGORY = "引当"
INCOMING_CATEGORY = "入荷予定"
NOT_CREATED_CATEGORY = "受注未作成"
KEEP_WATCH = timedelta(days=30)  # 自動で済みにするのは、警告が出てからこの日数まで
ORDER_DATE_MARGIN = timedelta(days=30)  # 受注日は警告より前。照合で受注を探す範囲をこれだけ広げる
INCOMING_KIND = 2  # T820引当.引当区分。1 は在庫、2 は発注残

SUPPLIER_SQL = """
SELECT M.受注番号, M.行番号, M.仕入先CD, S.仕入先名, S.当日出荷受付時間, M.欠品数
FROM dbo.T611受注明細 M
LEFT JOIN dbo.T430仕入先 S ON S.仕入先CD = M.仕入先CD
WHERE M.受注番号 IN ({marks})
"""

INCOMING_SQL = """
SELECT H.受注番号, H.行番号, H.倉庫CD, MAX(W.倉庫名), MAX(C.WebCD), SUM(H.数量),
       MAX(M.仕入先CD), MAX(S.仕入先名), MAX(S.当日出荷受付時間)
FROM dbo.T820引当 H
LEFT JOIN dbo.T611受注明細 M ON M.受注番号 = H.受注番号 AND M.行番号 = H.行番号
LEFT JOIN dbo.T430仕入先 S ON S.仕入先CD = M.仕入先CD
LEFT JOIN dbo.T410商品 C ON C.商品CD = H.商品CD
LEFT JOIN dbo.T250倉庫 W ON W.倉庫CD = H.倉庫CD
WHERE H.引当区分 = ? AND H.受注番号 IN ({marks})
GROUP BY H.受注番号, H.行番号, H.倉庫CD
ORDER BY H.受注番号, H.行番号, H.倉庫CD
"""


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _supplier(code, name, cutoff, shortage) -> dict:
    return {
        "仕入先CD": _text(code),
        "仕入先名": _text(name),
        "受付時間": _text(cutoff),  # 自由に書かれた文字。時刻として読まない
        "不足数": None if shortage is None else int(shortage),
    }


def _select(cursor, sql: str, numbers: list[int], *first) -> list:
    rows = []
    for start in range(0, len(numbers), IN_CHUNK):
        chunk = numbers[start:start + IN_CHUNK]
        cursor.execute(sql.format(marks=",".join("?" * len(chunk))), *first, *chunk)
        rows.extend(cursor.fetchall())
    return rows


def add_suppliers(cursor, rows: list[dict]) -> list[dict]:
    """区分「引当」の行に仕入先などを足した写しを返す。元の行は変えない（Chatwork の CSV に列を増やさないため）。"""
    numbers = sorted({int(row["受注番号"]) for row in rows
                      if row.get("区分") == SHORTAGE_CATEGORY and _text(row.get("受注番号")).isdigit()})
    found = {(str(row[0]), str(row[1])): _supplier(*row[2:]) for row in _select(cursor, SUPPLIER_SQL, numbers)}
    return [
        {**row, **found.get((_text(row.get("受注番号")), _text(row.get("明細番号"))), {})}
        if row.get("区分") == SHORTAGE_CATEGORY else dict(row)
        for row in rows
    ]


def incoming(cursor, successes: list[dict]) -> list[dict]:
    """取込結果の成功の行を受け取り、入荷予定に引き当たった明細を倉庫ごとに 1 行ずつ返す。"""
    codes = {_text(row.get("受注番号")): _text(row.get("注文番号")) for row in successes
             if _text(row.get("受注番号")).isdigit()}
    result = []
    for row in _select(cursor, INCOMING_SQL, [int(number) for number in codes], INCOMING_KIND):
        order_no, line_no, warehouse_cd, warehouse, web_cd, quantity, code, name, cutoff = row
        place = _text(warehouse) or f"倉庫CD {warehouse_cd}"
        result.append({
            "区分": INCOMING_CATEGORY,
            "受注番号": str(order_no),
            "注文番号": codes.get(str(order_no), ""),
            "明細番号": str(line_no),
            "WebCD": _text(web_cd),
            "内容": f"入荷予定（発注残）に {quantity} 個引き当たっています（{place}）。",
            **_supplier(code, name, cutoff, quantity),
        })
    return result


def incoming_failure_row(exc: BaseException) -> dict:
    """確かめられなかったとき。取込は成功しているので止めず、取込結果の警告として知らせる。"""
    return {
        "区分": INCOMING_CATEGORY,
        "受注番号": "",
        "注文番号": "-",
        "明細番号": "",
        "WebCD": "",
        "内容": f"入荷予定の引当を確かめられませんでした（{type(exc).__name__}）。この回の入荷予定は一覧に載りません。",
    }


# ---- 自動の消し込み（仕様「自動の消し込み」の条件の表） ----

ORDERS_SQL = "SELECT 受注番号 FROM dbo.T610受注 WHERE 受注番号 IN ({marks})"
DELETED_SQL = "SELECT 受注番号 FROM dbo.T616受注削除 WHERE 受注番号 IN ({marks})"
SHORTAGE_SQL = "SELECT 受注番号, 行番号, 欠品数 FROM dbo.T611受注明細 WHERE 受注番号 IN ({marks})"
INCOMING_LEFT_SQL = "SELECT DISTINCT 受注番号, 行番号 FROM dbo.T820引当 WHERE 引当区分 = ? AND 受注番号 IN ({marks})"


def resolved(cursor, rows: list[dict], now) -> dict[int, str]:
    """未処理の警告（order_warnings_store.open_rows）のうち、原因が解消したものの {ID: 理由} を返す。
    確実に分かるものだけを返す。明細が見つからない・欠品数が空のときは返さない（人が見て済みにする）。"""
    numbered = [row for row in rows if row["order_no"].isdigit()]
    numbers = sorted({int(row["order_no"]) for row in numbered})
    existing = {str(row[0]) for row in _select(cursor, ORDERS_SQL, numbers)}
    gone = [number for number in numbers if str(number) not in existing]
    deleted = {str(row[0]) for row in _select(cursor, DELETED_SQL, gone)}

    def orders_of(*categories) -> list[int]:
        return sorted({int(row["order_no"]) for row in numbered
                       if row["category"] in categories and row["order_no"] in existing})

    lines = orders_of(SHORTAGE_CATEGORY, INCOMING_CATEGORY)
    shortage = {(str(row[0]), str(row[1])): row[2] for row in _select(cursor, SHORTAGE_SQL, lines)}
    incoming_left = {(str(row[0]), str(row[1]))
                     for row in _select(cursor, INCOMING_LEFT_SQL, orders_of(INCOMING_CATEGORY), INCOMING_KIND)}
    off_warehouse = {row["受注番号"] for row in nekopos_check(
        cursor, [{"受注番号": str(number)} for number in orders_of(NEKOPOS_CATEGORY)])}
    # 受注番号の無い「受注未作成」だけ。番号があるのは「同じ注文番号で作成済み」の知らせで、直すものが無い
    codes = sorted({row["order_ref"] for row in rows
                    if row["category"] == NOT_CREATED_CATEGORY and not row["order_no"] and row["order_ref"] not in ("", "-")})
    states = read_states(cursor, codes, now - KEEP_WATCH - ORDER_DATE_MARGIN) if codes else {}

    result: dict[int, str] = {}
    for row in rows:
        category, number = row["category"], row["order_no"]
        key = (number, row["line_no"])
        no_shortage = key in shortage and shortage[key] is not None and int(shortage[key]) == 0
        if number in deleted:
            result[row["id"]] = "受注が削除されました"
        elif category == SHORTAGE_CATEGORY and no_shortage:
            result[row["id"]] = "欠品が解消しました"
        elif category == INCOMING_CATEGORY and no_shortage and key not in incoming_left:
            result[row["id"]] = "入荷予定への引当が無くなり、欠品もありません"
        elif category == NEKOPOS_CATEGORY and number in existing and number not in off_warehouse:
            result[row["id"]] = "横浜倉庫・大阪第１倉庫以外への引当が無くなりました"
        elif category == NOT_CREATED_CATEGORY and not number and states.get(row["order_ref"]) in (DONE, EXISTS):
            result[row["id"]] = "同じ注文番号の受注ができました"
    return result
