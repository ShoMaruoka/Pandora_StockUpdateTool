"""メルカリ出荷通知のための基幹（販売管理）の読み取り。SELECT だけを使い、書き込み SQL は持たない。

仕様: docs/メルカリ出荷通知_仕様.md「対象の送り状」「メルカリの注文の特定」
出荷元（引当・直送の発注）と接続は Amazon 出荷通知の ship_source をそのまま使う。
"""
from __future__ import annotations

from datetime import datetime

from ship_source import connect, read_planned_sources, read_warehouse_codes  # noqa: F401  本体がここから読む

CUSTOMER_CD = 300

# TW230 は 1 つの受注に明細の数だけ行がある。注文番号は同じなので 1 つだけ取る。
TARGETS_SQL = """
SELECT t.ID, t.受注番号, o.客先注文番号, w.注文番号, t.運送便CD, c.運送便名, t.伝票番号, t.出荷日, t.更新時間, t.区分, t.仕入先CD
FROM dbo.T940運送便伝票 t
JOIN dbo.T610受注 o ON o.受注番号 = t.受注番号
LEFT JOIN dbo.T220運送便 c ON c.運送便CD = t.運送便CD
OUTER APPLY (
    SELECT TOP 1 RTRIM(x.注文番号) AS 注文番号
    FROM dbo.TW230パンドラ連携 x
    WHERE x.受注番号 = o.受注番号 AND x.注文番号 IS NOT NULL
) w
WHERE o.得意先CD = ? AND o.客先注文番号 LIKE 'order[_]%' AND t.更新時間 >= ?
ORDER BY t.ID
"""
TARGET_KEYS = ("id", "order_no", "customer_no", "tw230_code", "carrier_cd", "carrier_name", "tracking", "ship_date",
               "updated", "kubun", "supplier_cd")


def read_targets(cursor, since: datetime) -> list[dict]:
    """得意先CD 300、客先注文番号が order_ で始まる受注の送り状のうち、更新時間が since 以降のもの。"""
    cursor.execute(TARGETS_SQL, CUSTOMER_CD, since)
    return [dict(zip(TARGET_KEYS, row)) for row in cursor.fetchall()]
