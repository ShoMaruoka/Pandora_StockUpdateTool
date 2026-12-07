"""注残取込の差分取り。基幹の TW230パンドラ連携 を台帳として読み、受注（T610受注）とも突き合わせる。SELECT だけを使う。

SO9610受注作成Forパンドラ の動き（doc/sql の 2026/11/20 版を読んで確認）:
- TW230 に同じ注文番号で 受注番号 が入った行があれば、その注文は「作成済み」として作らない
- 受注番号 IS NULL の行は、まだ SP が処理していない行。SP が排他で失敗するとこの状態で残り、
  次の SP がまとめて処理する。ここへ同じ注文を入れ直すと明細が倍になる
したがって、取込済み（受注番号あり）と未処理（受注番号なしの行だけ）の注文は流さない。
"""
from __future__ import annotations

DONE = "取込済み"
PENDING = "SP未処理"
EXISTS = "基幹に受注あり"  # TW230 を通らずに作られた受注
IN_CHUNK = 500  # IN 句に並べる数の上限（SQL Server の引数は 2100 まで）

STATE_SQL = """
SELECT RTRIM(注文番号),
       SUM(CASE WHEN 受注番号 IS NOT NULL THEN 1 ELSE 0 END),
       SUM(CASE WHEN 受注番号 IS NULL THEN 1 ELSE 0 END)
FROM dbo.TW230パンドラ連携
WHERE 注文番号 IN ({marks})
GROUP BY 注文番号
"""

EXISTING_ORDERS_SQL = "SELECT 客先注文番号, 備考 FROM dbo.T610受注 WHERE 受注日 >= ?"


def read_import_states(cursor, codes) -> dict[str, str]:
    """受注コードごとの TW230 の状態。TW230 に無い受注コードは返さない。"""
    wanted = list(dict.fromkeys(str(code).strip() for code in codes))
    states: dict[str, str] = {}
    for start in range(0, len(wanted), IN_CHUNK):
        chunk = wanted[start:start + IN_CHUNK]
        cursor.execute(STATE_SQL.format(marks=",".join("?" * len(chunk))), *chunk)
        for code, done, pending in cursor.fetchall():
            states[str(code).strip()] = judge_state(int(done or 0), int(pending or 0))
    return states


def customer_order_key(code: str) -> str:
    """SO9610 が受注（T610）の客先注文番号に入れる値。SO9610 の「オーダー番号」の CASE と同じ規則。"""
    code = code.strip()
    if code.startswith(("210619", "431717", "242335")):  # 楽天・pandora+・ライフプラザ
        return code[-10:]
    if code.startswith("pandora"):  # Yahoo!
        return code[3:]
    if len(code) > 3 and code[3] == "-":  # Amazon
        return "a-" + code[-7:]
    return "order_" + code[:10]  # メルカリ


def read_existing_orders(cursor, codes, since) -> set[str]:
    """基幹の受注（T610受注）に、TW230 を通らずにすでに作られている受注コード。

    2026-12-02 の dry-run で、TW230 に無い受注 129 件のうち 97 件が T610 にあった（別の経路で作られた受注）。
    SO9610 は TW230 しか見ないので、流すと二重受注になる。受注日が since 以降の受注の
    客先注文番号と備考を読み、SO9610 と同じ規則で変換した値か、Amazon の a-注文番号 と一致すれば「あり」とする。
    """
    cursor.execute(EXISTING_ORDERS_SQL, since)
    values: set[str] = set()
    for customer_no, remark in cursor.fetchall():
        for value in (customer_no, remark):
            if value is not None and str(value).strip():
                values.add(str(value).strip())
    found = set()
    for code in codes:
        code = str(code).strip()
        if customer_order_key(code) in values or ("a-" + code) in values:
            found.add(code)
    return found


def read_states(cursor, codes, since) -> dict[str, str]:
    """TW230 の状態に、TW230 に無いが基幹に受注がある受注コードを EXISTS として足す。"""
    states = read_import_states(cursor, codes)
    rest = [code for code in codes if str(code).strip() not in states]
    for code in read_existing_orders(cursor, rest, since) if rest else set():
        states[code] = EXISTS
    return states


def judge_state(done_rows: int, pending_rows: int) -> str | None:
    if done_rows > 0:
        return DONE
    if pending_rows > 0:
        return PENDING
    return None


def split_new(orders: list[dict], states: dict[str, str]) -> tuple[list[dict], list[dict], list[dict]]:
    """(新しく流す受注, 取込済みか基幹に受注あり, SP未処理で待つ受注) に分ける。"""
    new, done, pending = [], [], []
    for order in orders:
        state = states.get(str(order.get("code") or "").strip())
        if state in (DONE, EXISTS):
            done.append(order)
        elif state == PENDING:
            pending.append(order)
        else:
            new.append(order)
    return new, done, pending
