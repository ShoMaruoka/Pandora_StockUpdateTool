"""メルカリ出荷通知。基幹の送り状（自社出荷分）を、メルカリShops の新 API 群で発送完了にする。

    py -3 tools/mercari_ship_confirm.py                     まだ送っていない送り状を送る
    py -3 tools/mercari_ship_confirm.py --dry-run           メルカリの注文は読むが、荷物は作らず、記録もしない
    py -3 tools/mercari_ship_confirm.py --order 202309170   指定した基幹の受注番号 1 件だけを扱う

仕様: docs/メルカリ出荷通知_仕様.md
"""
from __future__ import annotations

import csv
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_ship_confirm import _failed, _open_log, _public_reason, _Tee, deliver  # noqa: E402
from mercari_ship_rules import (  # noqa: E402
    ACTION_RECORD,
    ACTION_SEND,
    ACTION_SKIP,
    ACTION_WAIT,
    FINISHED_STATES,
    STATE_CREATED,
    STATE_ERROR,
    STATE_SENT,
    Decision,
    decide_order,
    idempotency_key,
    judge,
    mixed_decisions,
    needs_shippings,
    resolve_order_id,
)
from mercari_shops import ApiRejected  # noqa: E402
from secrets_dir import app_root  # noqa: E402
from ship_rules import JST, is_mixed  # noqa: E402
from ship_sent import STATE_CHANGED, append_record, load_records, select_targets  # noqa: E402

ROOT = app_root()
EXIT = {"sent": 0, "failed": 1}
LOOKBACK = timedelta(days=7)
MAX_ERRORS = 20  # メルカリがエラーにした送り状がこれを超えたら、異常とみなして止める
AUDIT_NAME = "ship_audit_{stamp}.csv"
SENT_COLUMNS = ["T940_ID", "受注番号", "メルカリ注文番号", "荷物ID", "送り状番号", "運送便CD", "商品", "状態", "理由", "更新時間", "送った日時"]
AUDIT_COLUMNS = ["T940_ID", "受注番号", "客先注文番号", "メルカリ注文番号", "荷物ID", "送り状番号", "運送便CD", "商品", "扱い", "状態または理由"]
ACTION_LABELS = {ACTION_SEND: "送る", ACTION_RECORD: "記録だけ", ACTION_WAIT: "次の回", ACTION_SKIP: "送らない"}
RESUME_STATES = frozenset({STATE_CREATED, STATE_ERROR})  # 荷物ID があれば、その荷物の続きから送る
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass
class RunResult:
    status: str = "sent"
    reason: str = ""
    to_send: int = 0  # 送る予定だった送り状の数
    planned: list = field(default_factory=list)  # 送る予定の Decision（dry-run の通知の文面に使う）
    sent: list = field(default_factory=list)  # 送れた Decision
    errors: list = field(default_factory=list)  # (Decision, 理由)
    unsendable: list = field(default_factory=list)  # 送れない Judgement（出荷日が空など）
    notices: list = field(default_factory=list)  # 通知が要る Decision（キャンセル、注文が特定できないなど）
    changed: list = field(default_factory=list)  # (行, 送れたときの記録)
    recorded: list = field(default_factory=list)  # 記録だけの Decision（メルカリ側で発送済み、2箱目以降など）


def run(output_dir: Path, *, now: datetime, dry_run: bool, order: str | None, fetch_rows, fetch_planned,
        get_order, list_waiting, list_shippings, create, set_tracking, complete) -> RunResult:
    """1回分の処理。now は日本時間のタイムゾーン付き。メルカリを呼ぶ関数は引数で受け取る。"""
    from mercari_orders import created_shipping_ids, is_done

    result = RunResult()
    sent_path = output_dir / "sent.csv"
    stamp = now.strftime("%Y%m%d_%H%M%S")
    try:
        rows = fetch_rows(now.replace(tzinfo=None) - LOOKBACK)
        if order:
            rows = [r for r in rows if str(r.get("order_no")) == str(order)]
            print(f"order {order} 送り状 {len(rows)} 件")
        records = load_records(sent_path)
        selection = select_targets(rows, records, finished=FINISHED_STATES)
        result.changed = selection.changed
        judgements = [judge(row) for row in selection.targets]
        result.unsendable = [j for j in judgements if j.reason]
        decisions = _plan([j for j in judgements if not j.reason], records, fetch_planned, get_order, list_waiting,
                          lambda order_id: created_shipping_ids(list_shippings(order_id)))
    except (Exception, SystemExit) as exc:
        return _failed(result, _public_reason(exc))

    for d in decisions:
        if d.notify:
            result.notices.append(d)
        if d.action == ACTION_RECORD:
            result.recorded.append(d)
    _write_audit(output_dir / AUDIT_NAME.format(stamp=stamp), decisions)
    sends = [d for d in decisions if d.action == ACTION_SEND]
    result.to_send = len(sends)
    result.planned = sends
    print(f"送り状 {len(rows)} 件, 判定 {len(judgements)} 件, 送れない {len(result.unsendable)} 件, "
          f"送る {len(sends)} 件, 記録だけ {len(result.recorded)} 件, 送った後に変更 {len(result.changed)} 件")
    if dry_run:
        print("dry-run 荷物は作らず、記録もしません")
        return result

    sent_at = now.replace(tzinfo=None)

    def write(d: Decision, state: str, reason: str = "", shipping_id: str = "") -> None:
        append_record(sent_path, _record(d, state, sent_at, reason, shipping_id), SENT_COLUMNS)

    for row, _ in result.changed:
        append_record(sent_path, _changed_record(row, records, sent_at), SENT_COLUMNS)
    for d in decisions:
        if d.action == ACTION_RECORD:
            write(d, d.state)

    for d in sends:
        shipping_id = d.shipping_id
        try:
            if not shipping_id:
                shipping_id = create(idempotency_key(d.t940_id), d.order_id, d.products)
                write(d, STATE_CREATED, shipping_id=shipping_id)
            set_tracking(d.order_id, shipping_id, d.judgement.tracking)
            complete(d.order_id, shipping_id)
        except ApiRejected as exc:
            # メルカリはエラーを返しても処理が済んでいることがある。荷物の状態を読んで確かめる。
            if shipping_id and _done(list_shippings, is_done, d.order_id, shipping_id):
                write(d, STATE_SENT, shipping_id=shipping_id)
                result.sent.append(d)
                continue
            write(d, STATE_ERROR, reason=exc.reason, shipping_id=shipping_id)
            result.errors.append((d, exc.reason))
            if len(result.errors) > MAX_ERRORS:
                return _failed(result, f"メルカリがエラーにした送り状が {MAX_ERRORS} 件を超えたため止めました")
            continue
        except (Exception, SystemExit) as exc:
            return _failed(result, f"発送通知を止めました（送り状 {d.t940_id}）: {_public_reason(exc)}")
        write(d, STATE_SENT, shipping_id=shipping_id)
        result.sent.append(d)
    print(f"送れた {len(result.sent)} 件, エラー {len(result.errors)} 件")
    return result


def _plan(judgements, records, fetch_planned, get_order, list_waiting, created_shippings) -> list[Decision]:
    """注文を特定し、注文ごとにメルカリの注文を読んで、送り状ごとの扱いを決める。送る前にすべて決める。"""
    if not judgements:
        return []
    waiting = list_waiting() if any(not j.tw230_code for j in judgements) else []
    decisions: list[Decision] = []
    by_order: dict[str, list] = {}
    for j in judgements:
        order_id, reason = resolve_order_id(j, waiting)
        if reason:
            decisions.append(Decision(j, ACTION_SKIP, reason=reason, notify=True))
        else:
            by_order.setdefault(order_id, []).append(j)
    if not by_order:
        return decisions
    planned = fetch_planned(sorted({j.order_no for js in by_order.values() for j in js}))
    latest = _latest(records)
    for order_id, js in sorted(by_order.items(), key=lambda item: min(j.t940_id for j in item[1])):
        ids = {str(j.t940_id) for j in js}
        sources = set().union(*(planned.get(j.order_no, set()) for j in js))
        if is_mixed(sources):
            decisions += mixed_decisions(js, order_id)
            continue
        already_sent = any(r.get("メルカリ注文番号") == order_id and key not in ids and r.get("状態") in (STATE_SENT, STATE_CREATED)
                           for key, r in latest.items())
        resumes = {int(key): r["荷物ID"] for key, r in latest.items()
                   if key in ids and r.get("荷物ID") and r.get("状態") in RESUME_STATES}
        found = get_order(order_id)
        created = created_shippings(order_id) if needs_shippings(found, js, resumes, already_sent) else None
        for d in decide_order(found, order_id, js, already_sent=already_sent, resumes=resumes, created_shippings=created):
            if d.shipping_id and not d.skus:
                d.skus = latest.get(str(d.t940_id), {}).get("商品", "")  # 続きから送るときは、作ったときの商品を残す
            decisions.append(d)
    return decisions


def _done(list_shippings, is_done, order_id: str, shipping_id: str) -> bool:
    try:
        return is_done(list_shippings(order_id), shipping_id)
    except (Exception, SystemExit) as exc:
        print(f"荷物の状態を読めませんでした: {_public_reason(exc)}")
        return False


def _latest(records: list[dict]) -> dict[str, dict]:
    latest = {}
    for record in records:
        latest[record["T940_ID"]] = record
    return latest


def _record(d: Decision, state: str, sent_at: datetime, reason: str = "", shipping_id: str = "") -> dict:
    row = d.judgement.row
    updated = row.get("updated")
    return {
        "T940_ID": str(d.t940_id),
        "受注番号": "" if row.get("order_no") is None else str(row["order_no"]),
        "メルカリ注文番号": d.order_id,
        "荷物ID": shipping_id or d.shipping_id,
        "送り状番号": d.judgement.tracking,
        "運送便CD": "" if row.get("carrier_cd") is None else str(int(row["carrier_cd"])),
        "商品": d.skus,
        "状態": state,
        "理由": reason or (d.reason or ""),
        "更新時間": "" if updated is None else updated.isoformat(sep=" "),
        "送った日時": sent_at.strftime(TIME_FORMAT),
    }


def _changed_record(row: dict, records: list[dict], sent_at: datetime) -> dict:
    """送った後に送り状が変わったことを、新しい値で残す（同じ変更を毎回通知しない）。"""
    from ship_rules import normalize_tracking

    last = _latest(records).get(str(row["id"]), {})
    updated = row.get("updated")
    return {
        "T940_ID": str(row["id"]),
        "受注番号": "" if row.get("order_no") is None else str(row["order_no"]),
        "メルカリ注文番号": last.get("メルカリ注文番号", ""),
        "荷物ID": last.get("荷物ID", ""),
        "送り状番号": normalize_tracking(row.get("tracking")),
        "運送便CD": "" if row.get("carrier_cd") is None else str(int(row["carrier_cd"])),
        "商品": last.get("商品", ""),
        "状態": STATE_CHANGED,
        "理由": "",
        "更新時間": "" if updated is None else updated.isoformat(sep=" "),
        "送った日時": sent_at.strftime(TIME_FORMAT),
    }


def _write_audit(path: Path, decisions: list[Decision]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=AUDIT_COLUMNS)
        writer.writeheader()
        for d in decisions:
            j = d.judgement
            writer.writerow({
                "T940_ID": j.t940_id,
                "受注番号": j.order_no,
                "客先注文番号": j.row.get("customer_no"),
                "メルカリ注文番号": d.order_id,
                "荷物ID": d.shipping_id,
                "送り状番号": j.tracking,
                "運送便CD": j.row.get("carrier_cd"),
                "商品": d.skus,
                "扱い": ACTION_LABELS[d.action],
                "状態または理由": d.state or d.reason or "",
            })
    print(f"audit {path}")


# --- 起動 ---

def main(argv=None) -> int:
    """画面に出す内容を、output/mercari_ship/logs/ship_<日時>.log にも書く。"""
    args = list(sys.argv[1:] if argv is None else argv)
    output_dir = ROOT / "output" / "mercari_ship"
    log = _open_log(output_dir / "logs")
    console_out, console_err = sys.stdout, sys.stderr
    sys.stdout = _Tee(console_out, log)
    sys.stderr = _Tee(console_err, log)
    try:
        print(f"start {datetime.now():%Y-%m-%d %H:%M:%S} args {' '.join(args)}")
        code = _main(args, output_dir)
        print(f"exit {code}")
        return code
    finally:
        sys.stdout, sys.stderr = console_out, console_err
        if log is not None:
            log.close()


def _main(args: list[str], output_dir: Path) -> int:
    dry_run = "--dry-run" in args
    order = None
    if "--order" in args:
        index = args.index("--order")
        order = args[index + 1].strip() if index + 1 < len(args) else ""
        if not order.isdigit():
            print("--order には基幹の受注番号（数字）を指定してください。")
            return EXIT["failed"]
    connection = None
    now = datetime.now(timezone.utc).astimezone(JST)
    try:
        import mercari_orders as orders
        from mercari_ship_source import connect, read_planned_sources, read_targets
        from mercari_shops import load_client
        from wholesale_stock import load_config, redact

        client = load_client()
        print(f"mercari {client['env']}")
        config = load_config()
        try:
            connection = connect(config)
            cursor = connection.cursor()
        except Exception as exc:
            raise SystemExit("販売管理に接続できません: " + redact(str(exc), config)) from exc
        result = run(
            output_dir,
            now=now,
            dry_run=dry_run,
            order=order,
            fetch_rows=lambda since: read_targets(cursor, since),
            fetch_planned=lambda order_nos: read_planned_sources(cursor, order_nos),
            get_order=lambda order_id: orders.get_order(client, order_id),
            list_waiting=lambda: orders.list_waiting(client),
            list_shippings=lambda order_id: orders.list_shippings(client, order_id),
            create=_refuse_send if dry_run else (lambda key, order_id, products: orders.create_shipping(client, key, order_id, products)),
            set_tracking=_refuse_send if dry_run else (lambda order_id, shipping_id, code: orders.set_tracking(client, order_id, shipping_id, code)),
            complete=_refuse_send if dry_run else (lambda order_id, shipping_id: orders.complete(client, order_id, shipping_id)),
        )
    except (Exception, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code in (0, None):
            return 0
        result = _failed(RunResult(), _public_reason(exc))
    finally:
        if connection is not None:
            connection.close()
    try:
        from mercari_ship_notify import build_notices
        from ship_notify import daily_sent_count

        total = daily_sent_count(load_records(output_dir / "sent.csv"), now.date())
        deliver(build_notices(result, now=now, daily_total=total, dry_run=dry_run), dry_run=dry_run, output_dir=output_dir,
                post=_post_ship)
    except (Exception, SystemExit) as exc:  # 通知の失敗で、送った結果（終了コード）は変えない
        print(f"通知を作れませんでした: {_public_reason(exc)}")
    return EXIT[result.status]


def _post_ship(notice: dict) -> None:
    """Amazon 出荷通知と同じ部屋に送る（2026-12-10 決定）。"""
    from notify_chatwork import load_config, post_chatwork
    from secrets_dir import config_path

    post_chatwork(load_config(config_path("chatwork_ship.json")), notice)


def _refuse_send(*_args):
    raise AssertionError("dry-run では荷物を作らず、発送通知も送りません")


if __name__ == "__main__":
    raise SystemExit(main())
