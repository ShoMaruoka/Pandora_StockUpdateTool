"""メルカリ出荷通知の Chatwork 通知を組み立てる。Chatwork へは接続しない（送るのは notify_chatwork.post_chatwork）。

通知の種類といつ送るかは Amazon 出荷通知（ship_notify）と同じ。
- すぐ通知する: 送れた件数、メルカリのエラー、キャンセル、送った後の変更、failed。どれも記録に残るので一度だけ。
- 18:00 の回にまとめる: 記録に残らず毎回同じ結果になるもの（送り状番号の形、運送便、注文が特定できない、
  状態が想定外、配送方法、混在、出荷日か送り状番号が空のまま1日以上）。
仕様: docs/メルカリ出荷通知_仕様.md「通知」
"""
from __future__ import annotations

from datetime import datetime

from mercari_ship_rules import STATE_CANCELLED, STATE_MERCARI_SHIPPED
from ship_notify import EVENING_HOUR, MISSING_AFTER, MISSING_REASONS, _csv, _text

TITLE = "[メルカリ出荷通知]"

SENT_COLUMNS = ["メルカリ注文番号", "受注番号", "送り状番号", "運送便"]
ERROR_COLUMNS = ["メルカリ注文番号", "受注番号", "送り状番号", "理由"]
SKIPPED_COLUMNS = ["受注番号", "メルカリ注文番号", "送り状番号", "理由"]
MISSING_COLUMNS = ["受注番号", "メルカリ注文番号", "運送便", "入力日時"]
CHANGED_COLUMNS = ["受注番号", "メルカリ注文番号", "送った送り状番号", "今の送り状番号", "送った運送便CD", "今の運送便CD", "送った日時"]


def build_notices(result, *, now: datetime, daily_total: int, dry_run: bool = False) -> list[dict]:
    """mercari_ship_confirm の RunResult から、Chatwork へ送る投稿の一覧を作る。now は日本時間。"""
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
        orders = {d.order_id for d in boxes}
        shipped = sum(1 for d in result.recorded if d.state == STATE_MERCARI_SHIPPED)
        verb = "[dry-run] 発送通知を送る予定です" if dry_run else "発送通知を送りました"
        message = f"{TITLE} {verb}（注文 {len(orders)} 件、送り状 {len(boxes)} 件）。"
        if shipped:
            message += f"メルカリ側で発送済み {shipped} 件。"
        rows = [{"メルカリ注文番号": d.order_id, "受注番号": d.judgement.order_no, "送り状番号": d.judgement.tracking,
                 "運送便": _carrier(d.judgement.row)} for d in boxes]
        notices.append(_csv(message + total_line, rows, SENT_COLUMNS, f"mercari_ship_sent_{stamp}.csv"))
        total_line = ""

    if result.errors:
        rows = [{"メルカリ注文番号": d.order_id, "受注番号": d.judgement.order_no, "送り状番号": d.judgement.tracking,
                 "理由": reason} for d, reason in result.errors]
        notices.append(_csv(f"{TITLE} メルカリがエラーにした送り状が {len(rows)} 件あります。管理画面で確認してください。",
                            rows, ERROR_COLUMNS, f"mercari_ship_errors_{stamp}.csv"))

    cancelled = [d for d in result.notices if d.state == STATE_CANCELLED]
    if cancelled:
        notices.append(_csv(f"{TITLE} キャンセルされた注文の送り状が {len(cancelled)} 件あります。送っていません。",
                            [_skipped(d.judgement, "キャンセル", d.order_id) for d in cancelled], SKIPPED_COLUMNS,
                            f"mercari_ship_cancelled_{stamp}.csv"))

    if result.changed:
        rows = [{"受注番号": row.get("order_no"), "メルカリ注文番号": record.get("メルカリ注文番号", ""),
                 "送った送り状番号": record.get("送り状番号", ""), "今の送り状番号": str(row.get("tracking") or ""),
                 "送った運送便CD": record.get("運送便CD", ""), "今の運送便CD": row.get("carrier_cd"),
                 "送った日時": record.get("送った日時", "")} for row, record in result.changed]
        notices.append(_csv(f"{TITLE} 送った後に基幹で送り状が変わったものが {len(rows)} 件あります。自動では送り直していません。",
                            rows, CHANGED_COLUMNS, f"mercari_ship_changed_{stamp}.csv"))

    if evening:
        skipped = [_skipped(j, j.reason) for j in result.unsendable if j.reason not in MISSING_REASONS]
        skipped += [_skipped(d.judgement, d.reason, d.order_id) for d in result.notices if d.state != STATE_CANCELLED]
        if skipped:
            notices.append(_csv(f"{TITLE} 送らなかった送り状が {len(skipped)} 件あります。基幹を直すか、管理画面で入力してください。",
                                skipped, SKIPPED_COLUMNS, f"mercari_ship_skipped_{stamp}.csv"))
        limit = now.replace(tzinfo=None) - MISSING_AFTER
        missing = [j for j in result.unsendable
                   if j.reason in MISSING_REASONS and j.row.get("updated") is not None and j.row["updated"] <= limit]
        if missing:
            rows = [{"受注番号": j.order_no, "メルカリ注文番号": _order_label(j), "運送便": _carrier(j.row),
                     "入力日時": j.row["updated"].strftime("%Y-%m-%d %H:%M")} for j in missing]
            notices.append(_csv(f"{TITLE} 出荷日か送り状番号が空のまま1日以上たった送り状が {len(rows)} 件あります。基幹に入力してください。",
                                rows, MISSING_COLUMNS, f"mercari_ship_missing_{stamp}.csv"))
        if total_line and not notices:
            notices.append(_text(f"{TITLE} " + total_line))
    return notices


def _carrier(row: dict) -> str:
    return str(row.get("carrier_name") or row.get("carrier_cd") or "")


def _order_label(judgement, order_id: str = "") -> str:
    """分かっていればメルカリの注文番号、分からなければ TW230 の値か客先注文番号。"""
    return order_id or judgement.tw230_code or str(judgement.row.get("customer_no") or "")


def _skipped(judgement, reason, order_id: str = "") -> dict:
    return {"受注番号": judgement.order_no, "メルカリ注文番号": _order_label(judgement, order_id),
            "送り状番号": judgement.tracking or str(judgement.row.get("tracking") or ""), "理由": reason or ""}
