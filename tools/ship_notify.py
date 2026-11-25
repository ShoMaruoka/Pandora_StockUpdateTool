"""Amazon 出荷通知の Chatwork 通知を組み立てる。Chatwork へは接続しない（送るのは notify_chatwork.post_chatwork）。

通知の頻度（仕様「通知」）:
- すぐ通知する: 送れた件数、Amazon のエラー、キャンセル、送った後の変更、failed。どれも記録に残るので一度だけ。
- 18:00 の回にまとめる: 記録に残らず毎回同じ結果になるもの（注文番号の誤り、送れない運送便、
  注文が無い、明細が決まらない、出荷日か送り状番号が空のまま1日以上）。1日3回同じ通知が出ないようにする。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from notify_chatwork import FILE_LIMIT, _csv_bytes
from ship_rules import REASON_NO_SHIP_DATE, REASON_NO_TRACKING, STATE_AMAZON_SHIPPED, STATE_CANCELLED, STATE_SENT

TITLE = "[Amazon出荷通知]"
EVENING_HOUR = 18
MISSING_REASONS = frozenset({REASON_NO_SHIP_DATE, REASON_NO_TRACKING})
MISSING_AFTER = timedelta(days=1)

SENT_COLUMNS = ["Amazon注文番号", "受注番号", "送り状番号", "配送業者", "配送方法", "出荷日時"]
ERROR_COLUMNS = ["Amazon注文番号", "受注番号", "送り状番号", "理由"]
SKIPPED_COLUMNS = ["受注番号", "Amazon注文番号", "送り状番号", "理由"]
MISSING_COLUMNS = ["受注番号", "Amazon注文番号", "運送便", "入力日時"]
CHANGED_COLUMNS = ["受注番号", "Amazon注文番号", "送った送り状番号", "今の送り状番号", "送った運送便CD", "今の運送便CD", "送った日時"]


def build_ship_notices(result, *, now: datetime, daily_total: int, dry_run: bool = False) -> list[dict]:
    """RunResult から、Chatwork へ送る投稿の一覧を作る。now は日本時間。

    dry-run は送らないので、送る予定の送り状で文面を作る（画面に出して確かめるため）。
    """
    evening = now.hour >= EVENING_HOUR
    stamp = now.strftime("%Y%m%d_%H%M%S")
    notices: list[dict] = []
    total_line = f"本日の送信合計は {daily_total} 件です。" if evening else ""

    if result.status == "failed":
        remaining = max(result.to_send - len(result.sent) - len(result.errors), 0)
        notices.append(_text(f"{TITLE} 失敗しました。送れた {len(result.sent)} 件、エラー {len(result.errors)} 件、"
                             f"残り {remaining} 件。理由: {result.reason}"))
    elif result.sent or (dry_run and result.planned):
        boxes = result.planned if dry_run else result.sent
        orders = {p.judgement.amazon_order_id for p in boxes}
        shipped = sum(1 for d in result.recorded if d.state == STATE_AMAZON_SHIPPED)
        verb = "[dry-run] 出荷通知を送る予定です" if dry_run else "出荷通知を送りました"
        message = f"{TITLE} {verb}（注文 {len(orders)} 件、送り状 {len(boxes)} 件）。"
        if shipped:
            message += f"Amazon側で出荷済み {shipped} 件。"
        rows = [{"Amazon注文番号": p.judgement.amazon_order_id, "受注番号": p.judgement.order_no, "送り状番号": p.judgement.tracking,
                 "配送業者": p.judgement.carrier.get("carrierCode", ""), "配送方法": p.judgement.carrier.get("shippingMethod", ""),
                 "出荷日時": p.ship_date} for p in boxes]
        notices.append(_csv(message + total_line, rows, SENT_COLUMNS, f"ship_sent_{stamp}.csv"))
        total_line = ""

    if result.errors:
        rows = [{"Amazon注文番号": p.judgement.amazon_order_id, "受注番号": p.judgement.order_no,
                 "送り状番号": p.judgement.tracking, "理由": f"{status} {reason}".strip()}
                for p, status, reason in result.errors]
        notices.append(_csv(f"{TITLE} Amazon がエラーにした送り状が {len(rows)} 件あります。セラーセントラルで確認してください。",
                            rows, ERROR_COLUMNS, f"ship_errors_{stamp}.csv"))

    cancelled = [d for d in result.notices if d.state == STATE_CANCELLED]
    if cancelled:
        notices.append(_csv(f"{TITLE} キャンセルされた注文の送り状が {len(cancelled)} 件あります。送っていません。",
                            [_skipped_row(d.judgement, "キャンセル") for d in cancelled], SKIPPED_COLUMNS, f"ship_cancelled_{stamp}.csv"))

    if result.changed:
        rows = [{"受注番号": row.get("order_no"), "Amazon注文番号": str(row.get("remark") or "").replace("a-", "", 1).strip(),
                 "送った送り状番号": record.get("送り状番号", ""), "今の送り状番号": str(row.get("tracking") or ""),
                 "送った運送便CD": record.get("運送便CD", ""), "今の運送便CD": row.get("carrier_cd"),
                 "送った日時": record.get("送った日時", "")} for row, record in result.changed]
        notices.append(_csv(f"{TITLE} 送った後に基幹で送り状が変わったものが {len(rows)} 件あります。自動では送り直していません。",
                            rows, CHANGED_COLUMNS, f"ship_changed_{stamp}.csv"))

    if evening:
        skipped = [_skipped_row(j, j.reason) for j in result.unsendable if j.reason not in MISSING_REASONS]
        skipped += [_skipped_row(d.judgement, d.reason) for d in result.notices if d.state != STATE_CANCELLED]
        if skipped:
            notices.append(_csv(f"{TITLE} 送らなかった送り状が {len(skipped)} 件あります。基幹を直すか、セラーセントラルで入力してください。",
                                skipped, SKIPPED_COLUMNS, f"ship_skipped_{stamp}.csv"))
        limit = now.replace(tzinfo=None) - MISSING_AFTER
        missing = [j for j in result.unsendable
                   if j.reason in MISSING_REASONS and j.row.get("updated") is not None and j.row["updated"] <= limit]
        if missing:
            rows = [{"受注番号": j.order_no, "Amazon注文番号": j.amazon_order_id or "", "運送便": j.row.get("carrier_name") or j.row.get("carrier_cd"),
                     "入力日時": j.row["updated"].strftime("%Y-%m-%d %H:%M")} for j in missing]
            notices.append(_csv(f"{TITLE} 出荷日か送り状番号が空のまま1日以上たった送り状が {len(rows)} 件あります。基幹に入力してください。",
                                rows, MISSING_COLUMNS, f"ship_missing_{stamp}.csv"))
        if total_line and not notices:
            notices.append(_text(f"{TITLE} " + total_line))
    return notices


def daily_sent_count(records: list[dict], day: date) -> int:
    prefix = day.strftime("%Y-%m-%d")
    return sum(1 for r in records if r.get("状態") == STATE_SENT and str(r.get("送った日時", "")).startswith(prefix))


def _skipped_row(judgement, reason) -> dict:
    return {"受注番号": judgement.order_no, "Amazon注文番号": judgement.amazon_order_id or str(judgement.row.get("remark") or ""),
            "送り状番号": judgement.tracking or str(judgement.row.get("tracking") or ""), "理由": reason or ""}


def _text(message: str) -> dict:
    return {"message": message, "csv": None, "filename": None}


def _csv(message: str, rows: list[dict], columns: list[str], filename: str) -> dict:
    payload = _csv_bytes(rows, columns)
    if len(payload) > FILE_LIMIT:
        return _text(message + "CSVが5MBを超えたため、ファイルは添付していません。")
    return {"message": message, "csv": payload, "filename": filename}
