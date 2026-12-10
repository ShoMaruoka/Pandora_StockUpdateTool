"""Amazon 出荷通知の送り済みの記録（output/ship_confirm/sent.csv）。

送り状1件の扱いが決まるたびに1行追記する。同じ T940_ID の行が複数あれば、最後の行が今の状態である。
仕様: docs/Amazon出荷通知_仕様.md「送り済みの記録」
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ship_rules import (
    STATE_AMAZON_SHIPPED,
    STATE_CANCELLED,
    STATE_ERROR,
    STATE_SECOND_BOX,
    STATE_SENT,
    normalize_tracking,
)

# 送った後に基幹で送り状番号か運送便が変わったことを、通知済みとして残す状態
STATE_CHANGED = "送った後に変更"
FINISHED_STATES = frozenset({STATE_SENT, STATE_AMAZON_SHIPPED, STATE_CANCELLED, STATE_SECOND_BOX})

SENT_COLUMNS = [
    "T940_ID",
    "受注番号",
    "Amazon注文番号",
    "送り状番号",
    "運送便CD",
    "carrierCode",
    "出荷日時",
    "明細",
    "状態",
    "理由",
    "出荷元",
    "更新時間",
    "送った日時",
]
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass
class Selection:
    targets: list = field(default_factory=list)  # 今回判定する T940 の行
    changed: list = field(default_factory=list)  # (行, 送れたときの記録)。送らずに通知する


def make_record(row: dict, amazon_order_id: str | None, *, state: str, sent_at: datetime, carrier_code: str = "",
                ship_date: str = "", items=None, reason: str = "", source: tuple | None = None) -> dict:
    """T940 の行と判定の結果から、記録の1行を作る。"""
    updated = row.get("updated")
    return {
        "T940_ID": str(row["id"]),
        "受注番号": "" if row.get("order_no") is None else str(row["order_no"]),
        "Amazon注文番号": amazon_order_id or "",
        "送り状番号": normalize_tracking(row.get("tracking")),
        "運送便CD": "" if row.get("carrier_cd") is None else str(int(row["carrier_cd"])),
        "carrierCode": carrier_code,
        "出荷日時": ship_date,
        "明細": ";".join(f"{item['orderItemId']}:{item['quantity']}" for item in items or []),
        "状態": state,
        "理由": reason,
        "出荷元": "" if source is None else f"{source[0]}:{source[1]}",
        "更新時間": "" if updated is None else updated.isoformat(sep=" "),
        "送った日時": sent_at.strftime(TIME_FORMAT),
    }


def append_record(path: Path, record: dict, columns: list[str] | None = None) -> None:
    """1行ずつ追記する。途中で止まっても、それまでの分が残る。

    columns を省くと Amazon 出荷通知の列で書く（メルカリ出荷通知は自分の列を渡す）。
    """
    columns = SENT_COLUMNS if columns is None else columns
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8-sig" if new else "utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        if new:
            writer.writeheader()
        writer.writerow({column: record.get(column, "") for column in columns})


def load_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def select_targets(rows: list[dict], records: list[dict], finished=FINISHED_STATES) -> Selection:
    """記録と照らして、今回判定する行と、送った後に変わった行を分ける。

    finished は、次の回から送らない状態（省くと Amazon 出荷通知の状態）。
    """
    latest = _latest(records)
    sent = {}
    for record in records:
        if record.get("状態") == STATE_SENT:
            sent[record["T940_ID"]] = record
    selection = Selection()
    for row in rows:
        key = str(row["id"])
        last = latest.get(key)
        if last is None:
            selection.targets.append(row)
        elif last["状態"] == STATE_ERROR:
            if _updated_after(row.get("updated"), last.get("更新時間")):
                selection.targets.append(row)
        elif last["状態"] in (STATE_SENT, STATE_CHANGED):
            if differs(row, last):
                selection.changed.append((row, sent.get(key, last)))
        elif last["状態"] not in finished:
            selection.targets.append(row)  # 知らない状態は、もう一度判定する
    return selection


def sent_orders(records: list[dict]) -> set[str]:
    """このツールが一度でも送れた Amazon の注文番号。"""
    return {r["Amazon注文番号"] for r in records if r.get("状態") == STATE_SENT and r.get("Amazon注文番号")}


def sent_sources(records: list[dict]) -> dict[str, set]:
    """注文ごとの、このツールが送れた出荷元。"""
    result: dict[str, set] = {}
    for r in records:
        if r.get("状態") != STATE_SENT or not r.get("Amazon注文番号") or not r.get("出荷元"):
            continue
        kind, _, code = r["出荷元"].partition(":")
        result.setdefault(r["Amazon注文番号"], set()).add((kind, int(code)))
    return result


def _latest(records: list[dict]) -> dict[str, dict]:
    latest = {}
    for record in records:
        latest[record["T940_ID"]] = record
    return latest


def differs(row: dict, record: dict) -> bool:
    """送り状番号か運送便が、記録と違うか。"""
    carrier = "" if row.get("carrier_cd") is None else str(int(row["carrier_cd"]))
    return normalize_tracking(row.get("tracking")) != record.get("送り状番号", "") or carrier != record.get("運送便CD", "")


def _updated_after(updated, recorded: str | None) -> bool:
    if updated is None or not recorded:
        return False
    return updated > datetime.fromisoformat(recorded)
