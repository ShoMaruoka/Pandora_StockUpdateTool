"""卸在庫チェックの配信（画面が読む JSON）と、Chatwork の文面。

配信フォルダ（settings.json の WHOLESALE_ALERT_WEB_DIR）の data/ に書く。
- data/latest.json            最新の成功した実行の結果。画面が最初に読む
- data/results/YYYY-MM-DD.json 在庫取得日ごとの結果。14 日分を残す
- data/results/index.json      残っている日付の一覧（画面の日付の選択に使う）
- data/status.json             最後の実行の状態と、最後に成功した在庫取得日

どれも同じフォルダの一時ファイルに書き切ってから、名前を変えて差し替える（画面が書きかけを読まないように）。
認証情報・接続文字列・SQLite のファイルは、配信フォルダに置かない。
仕様: docs/卸在庫チェック_仕様.md「配信」「通知」
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
from pathlib import Path

from alert_rules import RULE_VERSION, date_shift

KEEP_RESULT_DAYS = 14
VERSION = 1
DATE_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")
# 画面に出す行の項目。在庫要確認・未照合と合わせても、1 日数十〜百行の想定。
ROW_KEYS = (
    "code", "jan", "name", "spec", "supplier", "g", "h", "i", "j", "special", "stock", "units", "ordered", "daily",
    "coverage", "needed", "cap", "short", "sku", "status", "shortDaily", "delta", "decline", "trendCoverage",
    "reason", "osaka", "yokoDays", "osakaDays", "yokoCheck", "osakaCheck", "warehouseAction",
    "orderStatus", "backlog", "backlogYoko", "backlogOsaka", "backlogWest", "dueDate", "dueYoko", "dueOsaka",
    "dueWest", "shortAfter", "orderNote",
)


def json_safe(value):
    """JSON にできない値を直す。Infinity は文字列 "Infinity"（画面で数に戻す）、NaN は null。"""
    if isinstance(value, float) and not math.isfinite(value):
        return None if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


def build_payload(result: dict, *, params: dict, counts: dict, stock_count: int, run_at: str, finished_at: str) -> dict:
    """結果の JSON。抽出されなかった商品の在庫は入れない。"""

    def row(g: dict) -> dict:
        return {k: g.get(k) for k in ROW_KEYS if k in g}

    warnings = []
    if not result["rows"]:
        warnings.append("対象期間に注文がありません。")
    if result["invalid"]:
        warnings.append(f"在庫データに空欄・不正な数量がある {len(result['invalid'])} 商品は、照合要確認 CSV に出します。")
    for code, reason in sorted((result.get("stockIssues") or {}).items()):
        warnings.append(f"WebCD {code}: {reason}")
    return json_safe(
        {
            "version": VERSION,
            "ruleVersion": RULE_VERSION,
            "runAt": run_at,
            "finishedAt": finished_at,
            "stockDate": result["stockDate"],
            "prevStockDate": result.get("prevStockDate"),
            "start": result["start"],
            "end": result["end"],
            "params": params,
            "share": result.get("share", params.get("share")),
            "counts": counts,
            "stockCount": stock_count,
            "matched": len(result["all"]),
            "orderRows": result["rows"],
            "warnings": warnings,
            "alerts": [row(g) for g in result["alerts"]],
            "invalid": [row(g) for g in result["invalid"]],
            "unknown": [{k: u[k] for k in ("sku", "name", "qty", "reason")} for u in result["unknown"]],
        }
    )


def write_json(path: Path, data) -> None:
    """一時ファイルに書き切ってから差し替える。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    handle, temp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def read_status(web_dir: Path) -> dict:
    path = web_dir / "data" / "status.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def publish_success(web_dir: Path, payload: dict, today: str) -> dict:
    """結果・latest・status を書き、古い結果を消す。status を返す。"""
    data = web_dir / "data"
    write_json(data / "results" / (payload["stockDate"] + ".json"), payload)
    write_json(data / "latest.json", payload)
    dates = _prune_results(data / "results", today)
    write_json(data / "results" / "index.json", {"dates": dates})
    status = {
        "state": "成功",
        "runAt": payload["runAt"],
        "finishedAt": payload["finishedAt"],
        "error": None,
        "lastSuccess": {"stockDate": payload["stockDate"], "finishedAt": payload["finishedAt"]},
    }
    write_json(data / "status.json", status)
    return status


def publish_failure(web_dir: Path, *, run_at: str, finished_at: str, error: str) -> dict:
    """status だけを失敗にする。latest と results は書き換えない。"""
    status = {
        "state": "失敗",
        "runAt": run_at,
        "finishedAt": finished_at,
        "error": error,
        "lastSuccess": read_status(web_dir).get("lastSuccess"),
    }
    write_json(web_dir / "data" / "status.json", status)
    return status


def _prune_results(folder: Path, today: str) -> list[str]:
    """15 日より前（今日から 14 日前より古い）の結果を消し、残った日付を新しい順に返す。"""
    limit = date_shift(today, -KEEP_RESULT_DAYS)
    dates = []
    for path in folder.glob("*.json"):
        if not DATE_FILE.match(path.name):
            continue
        day = path.stem
        if day < limit:
            path.unlink(missing_ok=True)
        else:
            dates.append(day)
    return sorted(dates, reverse=True)


def success_message(payload: dict, url: str) -> str:
    """担当者が動く件数を先に書く。"""
    c, day = payload["counts"], _md(payload["stockDate"])
    head = (
        f"卸在庫チェック {day}: 要発注・追加発注 {c['order_needed']}／納期超過 {c['overdue']}／入荷待ち {c['awaiting']}"
        f"（欠品 {c['stockout']}／緊急 {c['urgent']}／倉庫別のみ {c['warehouse']}／在庫要確認 {c['unknown_stock']}／未照合 {c['unmatched']}）"
    )
    if payload.get("cart"):
        from cart_judge import message

        head += "\n" + message(payload["cart"])
    return head + ("\n" + url if url else "")


def failure_message(error: str, last_success: dict | None, url: str) -> str:
    last = "なし"
    if last_success:
        last = f"{_md(last_success['stockDate'])}（{str(last_success.get('finishedAt') or '')[11:16]}）"
    text = f"卸在庫チェック: 今朝の算出に失敗しました。画面は最後に成功した {last}の結果のままです。\n理由: {error}"
    return text + ("\n" + url if url else "")


def _md(day: str) -> str:
    return f"{int(day[5:7])}/{int(day[8:10])}"
