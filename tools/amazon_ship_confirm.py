"""Amazon 出荷通知。基幹の送り状を、Amazon へ荷物ごとに出荷通知として送る。

    py -3 tools/amazon_ship_confirm.py                まだ送っていない送り状を送る
    py -3 tools/amazon_ship_confirm.py --dry-run      Amazon の注文は読むが、送らず、記録もしない
    py -3 tools/amazon_ship_confirm.py --order 250-1234567-1234567
                                                      指定した1注文だけを扱う

仕様: docs/Amazon出荷通知_仕様.md
"""
from __future__ import annotations

import csv
import sys
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

# スクリプトとして動かすときの読み込み先。exe では中に入っているので使わない。
SOURCE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE_ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from amazon_orders import OrdersError, shipment_body  # noqa: E402
from secrets_dir import app_root  # noqa: E402
from ship_rules import (  # noqa: E402
    ACTION_RECORD,
    ACTION_SEND,
    ACTION_SKIP,
    ACTION_WAIT,
    JST,
    STATE_ERROR,
    STATE_SECOND_BOX,
    STATE_SENT,
    Decision,
    Judgement,
    decide_mixed_order,
    decide_order,
    is_mixed,
    judge,
    package_source,
    parse_order_number,
    ship_datetime,
)
from ship_sent import (  # noqa: E402
    STATE_CHANGED,
    append_record,
    differs,
    load_records,
    make_record,
    select_targets,
    sent_orders,
    sent_sources,
)

ROOT = app_root()
EXIT = {"sent": 0, "failed": 1}
LOOKBACK = timedelta(days=7)
MAX_ERRORS = 20  # Amazon がエラーにした送り状がこれを超えたら、異常とみなして止める
CONTINUE_STATUSES = frozenset({400, 404})  # その送り状だけエラーにして続ける
AUDIT_NAME = "ship_audit_{stamp}.csv"
AUDIT_COLUMNS = ["T940_ID", "受注番号", "Amazon注文番号", "送り状番号", "運送便CD", "carrierCode", "shippingMethod", "出荷日時", "明細", "扱い", "状態または理由"]
ACTION_LABELS = {ACTION_SEND: "送る", ACTION_RECORD: "記録だけ", ACTION_WAIT: "次の回", ACTION_SKIP: "送らない"}


@dataclass
class Planned:
    """送る、または記録する送り状1件。"""

    decision: Decision
    source: tuple | None
    ship_date: str = ""
    body: dict | None = None

    @property
    def judgement(self) -> Judgement:
        return self.decision.judgement


@dataclass
class RunResult:
    status: str = "sent"
    reason: str = ""
    to_send: int = 0  # 送る予定だった送り状の数
    planned: list = field(default_factory=list)  # 送る予定の Planned（dry-run の通知の文面に使う）
    sent: list = field(default_factory=list)  # 送れた Planned
    errors: list = field(default_factory=list)  # (Planned, 応答コード, 理由)
    unsendable: list = field(default_factory=list)  # 送れない Judgement（出荷日が空など）
    notices: list = field(default_factory=list)  # 通知が要る Decision（キャンセル、注文が無いなど）
    changed: list = field(default_factory=list)  # (行, 送れたときの記録)
    recorded: list = field(default_factory=list)  # 記録だけの Decision（Amazon側で出荷済み、2箱目以降など）


def run(output_dir: Path, *, now: datetime, dry_run: bool, order: str | None, warehouse_codes,
        fetch_rows, fetch_planned, fetch_lines, fetch_existing, get_order, confirm) -> RunResult:
    """1回分の処理。now は日本時間のタイムゾーン付き。"""
    result = RunResult()
    sent_path = output_dir / "sent.csv"
    stamp = now.strftime("%Y%m%d_%H%M%S")
    try:
        rows = fetch_rows(now.replace(tzinfo=None) - LOOKBACK)
        if order:
            rows = [r for r in rows if parse_order_number(r.get("remark")) == order]
            print(f"order {order} 送り状 {len(rows)} 件")
        records = load_records(sent_path)
        selection = select_targets(rows, records)
        result.changed = selection.changed
        targets, replaced_changed, reentered = _split_reentered(selection.targets, records, fetch_existing)
        result.changed += replaced_changed
        judgements = [judge(row) for row in targets]
        result.unsendable = [j for j in judgements if j.reason]
        plans = _plan(judgements, records, warehouse_codes, now, fetch_planned, fetch_lines, get_order)
    except OrdersError as exc:
        return _failed(result, str(exc))
    except (Exception, SystemExit) as exc:
        return _failed(result, _public_reason(exc))

    for plan in plans:
        if plan.decision.notify:
            result.notices.append(plan.decision)
        if plan.decision.action == ACTION_RECORD:
            result.recorded.append(plan.decision)
    _write_audit(output_dir / AUDIT_NAME.format(stamp=stamp), plans)
    sends = [p for p in plans if p.decision.action == ACTION_SEND]
    result.to_send = len(sends)
    result.planned = sends
    print(f"送り状 {len(rows)} 件, 判定 {len(judgements)} 件, 送れない {len(result.unsendable)} 件, "
          f"送る {len(sends)} 件, 記録だけ {len(result.recorded)} 件, 送った後に変更 {len(result.changed)} 件")
    if dry_run:
        print("dry-run 出荷通知は送らず、記録もしません")
        return result

    sent_at = now.replace(tzinfo=None)
    for row in reentered:
        append_record(sent_path, make_record(row, parse_order_number(row.get("remark")), state=STATE_SECOND_BOX,
                                             sent_at=sent_at, reason="送った送り状を基幹で入れ直した（内容は同じ）",
                                             source=package_source(row, warehouse_codes)))
    for row, _ in result.changed:
        append_record(sent_path, make_record(row, parse_order_number(row.get("remark")), state=STATE_CHANGED,
                                             sent_at=sent_at, source=package_source(row, warehouse_codes)))
    for plan in plans:
        if plan.decision.action == ACTION_RECORD:
            append_record(sent_path, _record(plan, plan.decision.state, sent_at))

    for plan in sends:
        response = confirm(plan.judgement.amazon_order_id, plan.body)
        if response.ok:
            append_record(sent_path, _record(plan, STATE_SENT, sent_at))
            result.sent.append(plan)
            continue
        if response.status in CONTINUE_STATUSES:
            append_record(sent_path, _record(plan, STATE_ERROR, sent_at, reason=f"{response.status} {response.reason}".strip()))
            result.errors.append((plan, response.status, response.reason))
            if len(result.errors) > MAX_ERRORS:
                return _failed(result, f"Amazon がエラーにした送り状が {MAX_ERRORS} 件を超えたため止めました")
            continue
        return _failed(result, f"出荷通知を止めました（{response.status}）: {response.reason}")
    print(f"送れた {len(result.sent)} 件, エラー {len(result.errors)} 件")
    return result


def _split_reentered(targets: list[dict], records: list[dict], fetch_existing):
    """送った注文に現れた、まだ送っていない送り状を調べる。

    送ったときの送り状が基幹から消えていれば、入れ直しとみなす。送り状番号か運送便が違えば
    「送った後に変更」として通知し、同じなら黙って記録する。消えていなければ本当の2箱目なので、
    ふつうの判定（2箱目以降）に回す。戻り値は（判定に回す行、変更として通知する（行, 記録）、黙って記録する行）。
    """
    sent_by_order: dict[str, list[dict]] = {}
    for record in records:
        if record.get("状態") == STATE_SENT and record.get("Amazon注文番号"):
            sent_by_order.setdefault(record["Amazon注文番号"], []).append(record)
    candidates = [row for row in targets if parse_order_number(row.get("remark")) in sent_by_order]
    if not candidates:
        return targets, [], []
    orders = {parse_order_number(row.get("remark")) for row in candidates}
    existing = fetch_existing(sorted({int(r["T940_ID"]) for order in orders for r in sent_by_order[order]}))
    keep, changed, quiet = [], [], []
    for row in targets:
        sent_records = sent_by_order.get(parse_order_number(row.get("remark")))
        if not sent_records or any(int(r["T940_ID"]) in existing for r in sent_records):
            keep.append(row)
        elif any(not differs(row, r) for r in sent_records):
            quiet.append(row)
        else:
            changed.append((row, sent_records[-1]))
    return keep, changed, quiet


def _plan(judgements, records, warehouse_codes, now, fetch_planned, fetch_lines, get_order) -> list[Planned]:
    """注文ごとに Amazon の注文を読み、送り状ごとの扱いを決める。送る前にすべて決める。"""
    by_order: dict[str, list[Judgement]] = {}
    for j in judgements:
        if not j.reason:
            by_order.setdefault(j.amazon_order_id, []).append(j)
    if not by_order:
        return []
    planned = fetch_planned(sorted({j.order_no for js in by_order.values() for j in js}))
    already = sent_orders(records)
    sources_sent = sent_sources(records)
    plans = []
    for amazon_id, js in sorted(by_order.items(), key=lambda item: min(j.t940_id for j in item[1])):
        order = get_order(amazon_id)
        order_nos = sorted({j.order_no for j in js})
        sources = set().union(*(planned.get(no, set()) for no in order_nos))
        if is_mixed(sources):
            lines = {}
            for no in order_nos:
                lines.update(fetch_lines(no))
            decisions = decide_mixed_order(order, js, lines, warehouse_codes, sources_sent.get(amazon_id))
        else:
            decisions = decide_order(order, js, already_sent=amazon_id in already)
        for decision in decisions:
            plan = Planned(decision, package_source(decision.judgement.row, warehouse_codes))
            if decision.action == ACTION_SEND:
                row = decision.judgement.row
                plan.ship_date = ship_datetime(row["ship_date"], row.get("updated"), _created(order), now)
                plan.body = shipment_body(decision.t940_id, decision.judgement.carrier, decision.judgement.tracking,
                                          plan.ship_date, decision.items)
            plans.append(plan)
    return plans


def _record(plan: Planned, state: str, sent_at: datetime, reason: str = "") -> dict:
    j = plan.judgement
    return make_record(j.row, j.amazon_order_id, state=state, sent_at=sent_at, carrier_code=j.carrier.get("carrierCode", ""),
                       ship_date=plan.ship_date, items=plan.decision.items, reason=reason or (plan.decision.reason or ""),
                       source=plan.source)


def _write_audit(path: Path, plans: list[Planned]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=AUDIT_COLUMNS)
        writer.writeheader()
        for plan in plans:
            j, d = plan.judgement, plan.decision
            writer.writerow({
                "T940_ID": j.t940_id,
                "受注番号": j.order_no,
                "Amazon注文番号": j.amazon_order_id,
                "送り状番号": j.tracking,
                "運送便CD": j.row.get("carrier_cd"),
                "carrierCode": j.carrier.get("carrierCode", ""),
                "shippingMethod": j.carrier.get("shippingMethod", ""),
                "出荷日時": plan.ship_date,
                "明細": ";".join(f"{i['orderItemId']}:{i['quantity']}" for i in d.items),
                "扱い": ACTION_LABELS[d.action],
                "状態または理由": d.state or d.reason or "",
            })
    print(f"audit {path}")


def _created(order: dict | None) -> datetime | None:
    text = (order or {}).get("createdTime")
    if not text:
        return None
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _failed(result: RunResult, reason: str) -> RunResult:
    result.status = "failed"
    result.reason = reason
    print(f"失敗しました: {reason}")
    return result


def _public_reason(exc: BaseException) -> str:
    if isinstance(exc, SystemExit) and isinstance(exc.code, str):
        return exc.code
    for frame in traceback.extract_tb(exc.__traceback__):
        print(f"  at {Path(frame.filename).name}:{frame.lineno} {frame.name}")
    return type(exc).__name__


# --- 起動 ---

def main(argv=None) -> int:
    """画面に出す内容を、output/ship_confirm/logs/ship_<日時>.log にも書く。"""
    args = list(sys.argv[1:] if argv is None else argv)
    output_dir = ROOT / "output" / "ship_confirm"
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


def deliver(notices: list[dict], *, dry_run: bool, output_dir: Path, post) -> bool:
    """通知を送る。dry-run は送らず、文面を表示して CSV を preview に保存する。1件でも送れなければ False。"""
    ok = True
    for notice in notices:
        print(f"notice {notice['message']}")
        if dry_run:
            if notice.get("csv") is not None:
                path = output_dir / "preview" / notice["filename"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(notice["csv"])
                print(f"  preview {path}")
            continue
        try:
            post(notice)
        except (Exception, SystemExit) as exc:
            ok = False
            print(f"通知に失敗しました。出荷通知は取り消しません: {_public_reason(exc)}")
    return ok


def _post_ship(notice: dict) -> None:
    from notify_chatwork import load_config, post_chatwork
    from secrets_dir import config_path

    post_chatwork(load_config(config_path("chatwork_ship.json")), notice)


def _main(args: list[str], output_dir: Path) -> int:
    dry_run = "--dry-run" in args
    order = None
    if "--order" in args:
        index = args.index("--order")
        order = args[index + 1].strip() if index + 1 < len(args) else ""
        if parse_order_number("a-" + order) is None:
            print("--order には Amazon の注文番号（999-9999999-9999999）を指定してください。")
            return EXIT["failed"]
    connection = None
    now = datetime.now(timezone.utc).astimezone(JST)
    try:
        from amazon_orders import OrdersClient
        from ship_source import (
            connect,
            read_existing_ids,
            read_planned_sources,
            read_source_lines,
            read_targets,
            read_warehouse_codes,
        )
        from wholesale_stock import load_config, redact

        config = load_config()
        try:
            connection = connect(config)
            cursor = connection.cursor()
            warehouses = read_warehouse_codes(cursor)
        except Exception as exc:
            raise SystemExit("販売管理に接続できません: " + redact(str(exc), config)) from exc
        client = OrdersClient()
        result = run(
            output_dir,
            now=now,
            dry_run=dry_run,
            order=order,
            warehouse_codes=warehouses,
            fetch_rows=lambda since: read_targets(cursor, since),
            fetch_planned=lambda order_nos: read_planned_sources(cursor, order_nos),
            fetch_lines=lambda order_no: read_source_lines(cursor, order_no),
            fetch_existing=lambda ids: read_existing_ids(cursor, ids),
            get_order=client.get_order,
            confirm=_refuse_send if dry_run else client.confirm_shipment,
        )
    except (Exception, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code in (0, None):
            return 0
        result = _failed(RunResult(), _public_reason(exc))
    finally:
        if connection is not None:
            connection.close()
    try:
        from ship_notify import build_ship_notices, daily_sent_count

        total = daily_sent_count(load_records(output_dir / "sent.csv"), now.date())
        deliver(build_ship_notices(result, now=now, daily_total=total, dry_run=dry_run), dry_run=dry_run, output_dir=output_dir, post=_post_ship)
    except (Exception, SystemExit) as exc:  # 通知の失敗で、送った結果（終了コード）は変えない
        print(f"通知を作れませんでした: {_public_reason(exc)}")
    return EXIT[result.status]


def _refuse_send(order_id, body):
    raise AssertionError("dry-run では出荷通知を送りません")


class _Tee:
    """画面とログの両方に書く。片方で失敗しても、もう片方には書く。"""

    def __init__(self, *streams) -> None:
        self.streams = [stream for stream in streams if stream is not None]

    def write(self, text: str) -> int:
        for stream in self.streams:
            try:
                stream.write(text)
                stream.flush()
            except Exception:
                pass
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            try:
                stream.flush()
            except Exception:
                pass

    def isatty(self) -> bool:
        return False


def _open_log(folder: Path):
    try:
        folder.mkdir(parents=True, exist_ok=True)
        return (folder / f"ship_{datetime.now():%Y%m%d_%H%M%S}.log").open("a", encoding="utf-8-sig")
    except OSError:
        return None


if __name__ == "__main__":
    raise SystemExit(main())
