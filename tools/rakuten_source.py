"""楽天・Yahoo 注文更新の基幹の読み取りと、TT200RMS受注更新データ への記録。

接続先は PandoraDB（pandoradb.json）だけ。Medical のテーブルは、ストアドと同じくリンクサーバー経由で読む。
書くのは TT200RMS受注更新データ だけ（仕様 Open Questions 6）。
仕様: docs/楽天注文更新_仕様.md「ストアドの中身」
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from rakuten_rules import OrderLine, Slip
from secrets_dir import config_path

CONFIG_NAME = "pandoradb.json"
REQUIRED_KEYS = ("driver", "server", "database", "uid", "password")
MEDICAL = "[10.194.5.55].Medical.[dbo]"

INFO_SQL = "SET NOCOUNT ON; EXEC [dbo].[TT403受注情報取得] @客先注文番号 = ?, @得意先CD = ?"
SLIPS_SQL = (
    "SET NOCOUNT ON; EXEC [dbo].[TT400運送便番号取得_発送日指定] "
    "@客先注文番号 = ?, @得意先CD = ?, @出荷日期間開始 = ?, @出荷日期間終了 = ?"
)
# TT400運送便番号取得_CHK と同じ中身。ストアドは得意先CD が 300 に固定なので、得意先CD を渡す
WAREHOUSE_SQL = f"""
SELECT A.倉庫CD
FROM (
    SELECT DISTINCT 受注番号, 倉庫CD FROM {MEDICAL}.T820引当
    WHERE 受注番号 IN (SELECT 受注番号 FROM {MEDICAL}.T610受注 WHERE 得意先CD = ? AND 客先注文番号 = ?)
) A
LEFT JOIN (
    SELECT T940.受注番号, T940.区分
    FROM {MEDICAL}.T940運送便伝票 T940
    INNER JOIN [dbo].[MT601配送会社紐付け] M ON T940.運送便CD = M.運送便CD
    WHERE T940.受注番号 IN (SELECT 受注番号 FROM {MEDICAL}.T610受注 WHERE 得意先CD = ? AND 客先注文番号 = ?)
) B ON A.受注番号 = B.受注番号 AND A.倉庫CD = B.区分
"""
ORDER_DATES_SQL = f"SELECT 受注日 FROM {MEDICAL}.T610受注 WHERE 得意先CD = ? AND 客先注文番号 = ?"
# 受注の明細（No.67）。明細の無い受注も 1 行返る（受注番号が 2 件以上かを数えるため）
LINES_SQL = f"""
SELECT T610.受注番号, T610.出荷日, T611.仕入数, T611.在庫引当数, T611.入庫予定数, T611.欠品数, T611.担当CHK, T611.納品CHK
FROM {MEDICAL}.T610受注 T610
LEFT JOIN {MEDICAL}.T611受注明細 T611 ON T610.受注番号 = T611.受注番号
WHERE T610.得意先CD = ? AND T610.客先注文番号 = ?
"""
TT200_DELETE_SQL = "DELETE FROM [dbo].[TT200RMS受注更新データ] WHERE ROrderID = ?"
TT200_INSERT_SQL = "INSERT INTO [dbo].[TT200RMS受注更新データ] (ROrderID, 処理Flg, 更新日) VALUES (?, 1, ?)"


def load_config(path: Path | None = None) -> dict:
    path = Path(path) if path else config_path(CONFIG_NAME)
    if not path.exists():
        raise SystemExit(f"認証ファイルがありません: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    missing = [k for k in REQUIRED_KEYS if not str(data.get(k) or "").strip()]
    if missing:
        raise SystemExit(f"{path.name} に足りない項目: {', '.join(missing)}")
    return data


def connection_string(config: dict) -> str:
    return (
        f"DRIVER={{{config['driver']}}};SERVER={config['server']};DATABASE={config['database']};"
        f"UID={config['uid']};PWD={config['password']}"
    )


def redact(text: str, config: dict) -> str:
    for key in ("password", "uid"):
        value = str(config.get(key) or "")
        if value:
            text = text.replace(value, "***")
    return text


def connect(config: dict, *, readonly: bool = True, connect_fn=None):
    """PandoraDB へつなぐ。読むときは読み取り専用。失敗の文面から秘密情報を伏せる。"""
    if connect_fn is None:
        import pyodbc

        connect_fn = pyodbc.connect
    try:
        return connect_fn(connection_string(config), timeout=30, readonly=readonly, autocommit=False)
    except Exception as exc:  # noqa: BLE001 接続の失敗はすべて止める
        raise SystemExit("PandoraDB に接続できません: " + redact(str(exc), config)) from None


def _rows(cursor) -> list[dict]:
    """結果のある最初の結果セットを辞書の一覧にする（SET NOCOUNT ON でも念のため空の結果は飛ばす）。"""
    while cursor.description is None:
        if not cursor.nextset():
            return []
    names = [c[0] for c in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def read_info(cursor, customer_no: str, customer_cd: str) -> dict | None:
    """TT403受注情報取得。基幹に受注が無ければ None。"""
    cursor.execute(INFO_SQL, customer_no, customer_cd)
    rows = _rows(cursor)
    if not rows:
        return None
    first = rows[0]
    return {"ship": str(first.get("出荷日") or ""), "memo": str(first.get("メモ") or "")}


def _to_date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def read_slips(cursor, customer_no: str, customer_cd: str, start: date, end: date) -> list[Slip]:
    """TT400運送便番号取得_発送日指定。受注の出荷日が期間にある送り状。"""
    cursor.execute(SLIPS_SQL, customer_no, customer_cd, datetime.combine(start, datetime.min.time()),
                   datetime.combine(end, datetime.max.time().replace(microsecond=0)))
    slips = []
    for row in _rows(cursor):
        slips.append(Slip(
            tracking=str(row.get("伝票番号") or "").strip(),
            carrier=str(row.get("楽天配送会社CD") or "").strip(),
            ship_date=_to_date(row.get("出荷日")),
            flag=int(row.get("運送便フラグ") or 0),
        ))
    return [s for s in slips if s.tracking]


def is_multi_warehouse(cursor, customer_no: str, customer_cd: str) -> bool:
    """今のツールと同じく、引当の倉庫ごとの行が 2 行以上なら複数倉庫。"""
    cursor.execute(WAREHOUSE_SQL, customer_cd, customer_no, customer_cd, customer_no)
    return len(cursor.fetchall()) > 1


def read_order_dates(cursor, customer_no: str, customer_cd: str) -> list[date]:
    cursor.execute(ORDER_DATES_SQL, customer_cd, customer_no)
    return [d for d in (_to_date(r[0]) for r in cursor.fetchall()) if d]


def read_lines(cursor, customer_no: str, customer_cd: str) -> list[OrderLine]:
    """受注の明細。担当CHK・納品CHK は 1 が「付いている」（2 は付いていない）。"""
    cursor.execute(LINES_SQL, customer_cd, customer_no)
    return [OrderLine(
        order_no=row["受注番号"],
        ship_date=_to_date(row["出荷日"]),
        direct=int(row["仕入数"] or 0),
        stock=int(row["在庫引当数"] or 0),
        incoming=int(row["入庫予定数"] or 0),
        short=int(row["欠品数"] or 0),
        tanto=int(row["担当CHK"] or 0) == 1,
        nouhin=int(row["納品CHK"] or 0) == 1,
    ) for row in _rows(cursor)]


def write_tt200(connection, order_no: str, now: datetime) -> None:
    """同じ注文の行を消してから 1 行書く（今のツールと同じ）。1 つのトランザクション。"""
    cursor = connection.cursor()
    try:
        cursor.execute(TT200_DELETE_SQL, order_no)
        cursor.execute(TT200_INSERT_SQL, order_no, now)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
