"""メルカリShops の在庫更新（営業日の 11:00・13:30・16:00）。dry-run は監査までで、在庫数は送らない。

仕様: docs/メルカリ在庫更新_仕様.md。在庫の取得・計算・営業日の判定・通知は、夜間在庫更新（nightly_amazon）と同じものを使う。
"""
from __future__ import annotations

import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

# スクリプトとして動かすときの読み込み先。exe では中に入っているので使わない。
SOURCE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE_ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import nightly_amazon as shared  # noqa: E402
from adjusted_stock import warehouse_stock  # noqa: E402
from engine import build_master, parse_sku  # noqa: E402
from item_master import webcd_key  # noqa: E402
from mercari_gate import MercariRun, decide, planned_quantity, target_variants  # noqa: E402
from mercari_products import ListUnavailable, TooManyRejected, check_count, load_counts, save_counts, send_all  # noqa: E402
from notify_chatwork import MERCARI, build_notice, build_notices, rejected_columns, updated_columns, with_elapsed, zeroed_rows  # noqa: E402
from quote_stock import quote_quantity  # noqa: E402
from secrets_dir import app_root  # noqa: E402
import ship_kind  # noqa: E402
from ship_kind import DIRECT, MAIL, PARCEL  # noqa: E402

ROOT = app_root()
EXIT = {"sent": 0, "failed": 1}
SKU = MERCARI["sku"]
AUDIT_COLUMNS = updated_columns(MERCARI) + ["送るかどうか", "配送区分", "備考"]
DIRECT_MARK = "送らない（メーカー直送）"


def run(output_dir, *, dry_run, fetch_wholesale, fetch_free, fetch_variants, send_batch, send_one, fetch_quotes=None, sku=None, now=None, notify=None, counts_path=None, fetch_regular=None, elapsed=None, ship_table_path=None) -> int:
    """在庫とメルカリの SKU を読み、監査 CSV を書いてから送る。dry-run は送らない。sku があればその1件だけ送る。

    ship_table_path があるとき、Amazon の配送パターンの表（夜間在庫更新が書く）で SKU の配送区分を決める（No.48）。
    表が無い・読めない・7 日より古いときは failed にして送らない。
    """
    output_dir = Path(output_dir)
    warehouses = fetch_wholesale()
    free = fetch_free()
    parcel_stock = {str(webcd): warehouse_stock(rows, PARCEL) for webcd, rows in warehouses.items()}
    mail_stock = {str(webcd): warehouse_stock(rows, MAIL) for webcd, rows in warehouses.items()}
    master = build_master(parcel_stock, free)
    mail_master = build_master(mail_stock, free)

    list_reason = ""
    try:
        variants = fetch_variants()
    except ListUnavailable as exc:
        variants = []
        list_reason = str(exc)
    targets = target_variants(variants)
    if not list_reason:
        previous = {} if counts_path is None else load_counts(counts_path)
        list_reason = check_count(len(targets), previous)
        if not list_reason and counts_path is not None:
            save_counts(counts_path, len(targets))
    print(f"variants {len(variants)} targets {len(targets)}")

    kinds = None
    whys: dict[str, str] = {}
    if ship_table_path is not None and not list_reason:
        table = ship_kind.load_table(ship_table_path, now or datetime.now())
        if not table["ok"]:
            list_reason = table["reason"] + "。メーカー直送が分からないため送っていません"
        else:
            print(f"ship table {table['created_at']:%Y-%m-%d %H:%M} rows {len(table['groups'])}")
            by_webcd = ship_kind.webcd_kinds(table["groups"])
            kinds = {}
            for row in targets:
                code = str(row["sku"]).strip()
                kinds[code], whys[code] = ship_kind.mercari_kind(code, table["groups"], by_webcd)

    quote_numbers = sorted({str(row["sku"]).strip() for row in targets if parse_sku(str(row["sku"]).strip()).operation == "quote"})
    bundles = {} if fetch_quotes is None or not quote_numbers else fetch_quotes(quote_numbers)
    quotes = _quotes(quote_numbers, bundles, master)
    mail_quotes = _quotes(quote_numbers, bundles, mail_master)

    if list_reason:
        decision = MercariRun("failed", len(targets), 0, 0, list_reason)
    else:
        decision = decide(targets, master, quotes, kinds=kinds, mail_master=mail_master, mail_quotes=mail_quotes)
    masters = {PARCEL: (master, quotes), MAIL: (mail_master, mail_quotes)}

    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    audit_path = output_dir / f"mercari_audit_{stamp}.csv"
    target = None
    if sku and decision.action == "sent":
        target = next((item for item in decision.updates if item["sku"] == str(sku)), None)
    sending = set()
    if decision.action == "sent":
        if sku:
            sending = {target["sku"]} if target is not None else set()
        else:
            sending = {item["sku"] for item in decision.updates}
    audit_rows = [_audit_row(row, masters, decision, sending, kinds, whys) for row in targets]
    shared._write_csv(audit_path, AUDIT_COLUMNS, audit_rows)
    print(f"action {decision.action}")
    print(f"listed {decision.listed} planned {len(sending)} unchanged {len(decision.unchanged)} held {len(decision.held)} skipped {decision.skipped} duplicated {len(decision.duplicated)} direct {len(decision.direct)}")
    print(f"quote decided {len(quotes)} skipped {len(quote_numbers) - len(quotes)}")
    if decision.reason:
        print(f"reason {decision.reason}")
    print(f"audit {audit_path}")

    audit_by_sku = {row[SKU]: row for row in audit_rows}
    posted = 0
    sent_skus: set[str] = set()
    remaining = 0
    send_error = None
    rejected: list[dict] = []
    if not dry_run and sku and target is not None:
        try:
            send_one(target)
            posted = 1
            sent_skus.add(target["sku"])
        except (Exception, SystemExit) as exc:
            send_error = exc
            print(f"error {target['sku']} {shared._public_reason(exc)}")
    elif not dry_run and not sku and decision.action == "sent" and decision.updates:
        sent_path = output_dir / f"mercari_sent_{stamp}.csv"
        rejected_path = output_dir / f"mercari_rejected_{stamp}.csv"

        def on_sent(items) -> None:
            nonlocal posted
            for item in items:
                posted += 1
                sent_skus.add(item["sku"])
                shared._append_csv(sent_path, updated_columns(MERCARI), audit_by_sku[item["sku"]])

        def on_rejected(pair) -> None:
            item, reason = pair
            row = dict(audit_by_sku[item["sku"]], 理由=reason)
            rejected.append(row)
            shared._append_csv(rejected_path, rejected_columns(MERCARI), row)

        try:
            send_all(decision.updates, send_batch, on_sent=on_sent, on_rejected=on_rejected)
        except (Exception, SystemExit) as exc:
            send_error = exc
            print(f"error {shared._public_reason(exc)}")
        remaining = len(decision.updates) - posted - len(rejected)
        print(f"sent {posted} rejected {len(rejected)} remaining {remaining}")
    print(f"requests sent {posted}")

    refused = {row[SKU] for row in rejected}
    notice_rows = [dict(row, 送るかどうか="送らない") if row[SKU] in refused else row for row in audit_rows]
    if send_error is not None:
        # 途中で止まったときは、実際に送れた行だけを「送る」のまま残し、更新の CSV に入れる。
        notice_rows = [row if row[SKU] in sent_skus else dict(row, 送るかどうか="送らない") for row in notice_rows]
    notes: list[str] = []
    zeroed_skus = set()
    candidates = zeroed_rows(notice_rows)
    if fetch_regular is not None and send_error is None and candidates:
        try:
            regular = fetch_regular([row["WebCD"] for row in candidates])
        except (Exception, SystemExit):
            notes.append("定番在庫を読めなかったため、定番在庫以外で 0 にした一覧は送っていません。")
            print("note 定番在庫を読めませんでした")
        else:
            zeroed_skus = {row[SKU] for row in candidates if regular.get(webcd_key(row["WebCD"])) == 2}
            print(f"zeroed irregular {len(zeroed_skus)} of {len(candidates)}")

    if send_error is not None:
        action = "failed"
        reason = shared._public_reason(send_error)
        if not sku:
            reason += f" 未送信 {remaining} 件"
        exit_code = EXIT["failed"]
    elif sku and decision.action == "sent" and target is None:
        if str(sku) in decision.direct:
            print(f"note {sku} は配送区分がメーカー直送のため送りません")
        if any(item["sku"] == str(sku) for item in decision.held) or str(sku) in decision.unchanged or str(sku) in decision.direct:
            action, reason, exit_code = "sent", "", EXIT["sent"]
        else:
            action, reason, exit_code = "failed", "数量が決まらないSKUです", EXIT["failed"]
    else:
        action, reason, exit_code = decision.action, decision.reason, EXIT[decision.action]

    notices = build_notices(
        dry_run=False,
        action=action,
        reason=reason,
        sent_count=posted,
        audit_rows=notice_rows,
        held_skus={item["sku"] for item in decision.held},
        stamp=stamp,
        requested_sku=None if dry_run else sku,
        limited=bool(sku) and action == "sent" and posted == 1,
        notes=notes,
        zeroed_skus=zeroed_skus,
        elapsed=shared._elapsed_text(elapsed),
        rejected_rows=rejected,
        profile=MERCARI,
    )
    if dry_run:
        shared._save_preview(output_dir, notices)
        notices = []
    if notify is not None:
        for notice in notices:
            try:
                notify(notice)
            except (Exception, SystemExit):
                print("通知に失敗しました。在庫の再送はしません。")
                break
    return exit_code


def _quotes(numbers: list[str], bundles: dict, master: dict) -> dict:
    """見積番号の SKU ごとの数量。区分ごとの master で 1 回ずつ呼ぶ。"""
    available = {key: int(info["available"]) for key, info in master.items()}
    quotes = {}
    for number in numbers:
        bundle = bundles.get(number)
        result = quote_quantity(None if bundle is None else bundle["header"], [] if bundle is None else bundle["lines"], available)
        if result is not None:
            quotes[number] = result
    return quotes


def _audit_row(row: dict, masters: dict, decision: MercariRun, sending: set, kinds: dict | None = None, whys: dict | None = None) -> dict:
    sku = str(row["sku"]).strip()
    old = int(row.get("stock") or 0)
    kind = (kinds or {}).get(sku, PARCEL)
    ship_label = "" if kinds is None else ship_kind.label(kind, (whys or {}).get(sku, ""))
    if kind == DIRECT and sku not in decision.duplicated:
        return {
            SKU: sku,
            "WebCD": parse_sku(sku).webcd or "",
            "商品名": str(row.get("name") or ""),
            "更新前数量": str(old),
            "更新後数量": str(old),
            "送るかどうか": DIRECT_MARK,
            "配送区分": ship_label,
            "備考": "" if decision.action == "sent" else "送信なし（失敗）",
        }
    master, quotes = masters[MAIL if kind == MAIL else PARCEL]
    planned = planned_quantity(sku, master, quotes)
    held = {item["sku"] for item in decision.held}
    if sku in decision.duplicated:
        note, after = "重複", old
    elif planned is None:
        note, after = "数量が決まらない", old
    elif sku in held:
        note, after = "急減", planned["quantity"]
    elif sku in decision.unchanged:
        note, after = "同数", planned["quantity"]
    else:
        note, after = "", planned["quantity"]
    if decision.action != "sent":
        note = note or "送信なし（失敗）"
    webcd = "" if planned is None else planned["webcd"]
    if not webcd and sku in decision.duplicated:
        webcd = parse_sku(sku).webcd or ""
    return {
        SKU: sku,
        "WebCD": webcd,
        "商品名": str(row.get("name") or ""),
        "更新前数量": str(old),
        "更新後数量": str(after),
        "送るかどうか": "送る" if sku in sending else "送らない",
        "配送区分": ship_label,
        "備考": note,
    }


def main(argv=None) -> int:
    """画面に出す内容を、output/logs/mercari_<日時>.log にも書く。タスク スケジューラでは画面が残らないため。"""
    args = list(sys.argv[1:] if argv is None else argv)
    log = _open_log(ROOT / "output" / "logs")
    console_out, console_err = sys.stdout, sys.stderr
    sys.stdout = shared._Tee(console_out, log)
    sys.stderr = shared._Tee(console_err, log)
    try:
        print(f"start {datetime.now():%Y-%m-%d %H:%M:%S} args {' '.join(args)}")
        if log is None:
            print("ログを書けません。画面にだけ出します。")
        code = _main(args)
        print(f"exit {code}")
        return code
    finally:
        sys.stdout, sys.stderr = console_out, console_err
        if log is not None:
            log.close()


def _open_log(folder: Path):
    try:
        folder.mkdir(parents=True, exist_ok=True)
        return (folder / f"mercari_{datetime.now():%Y%m%d_%H%M%S}.log").open("a", encoding="utf-8-sig")
    except OSError:
        return None


def _main(args: list[str]) -> int:
    started = time.monotonic()

    def elapsed() -> float:
        return time.monotonic() - started

    dry_run = "--dry-run" in args
    try:
        sku = shared._option(args, "--sku")
        if "--force" in args:
            print("force 営業日の判定をしません")
        else:
            reason = _closed_today()
            if reason:
                print(f"skip 休業日（{reason}）")
                return 0
        client = _load_client()
        print(f"mercari {client['env']}")
        return run(
            ROOT / "output",
            dry_run=dry_run,
            sku=sku,
            fetch_wholesale=shared._fetch_wholesale,
            fetch_free=shared._fetch_free,
            fetch_variants=lambda: _fetch_variants(client),
            send_batch=_refuse_send if dry_run else (lambda batch: _send_batch(client, batch)),
            send_one=_refuse_send if dry_run else (lambda item: _send_one(client, item)),
            fetch_quotes=shared._fetch_quotes,
            fetch_regular=shared._fetch_regular,
            counts_path=ROOT / "output" / "mercari_counts.json",
            ship_table_path=ROOT / "output" / ship_kind.TABLE_NAME,
            notify=None if dry_run else _notify,
            elapsed=elapsed,
        )
    except (Exception, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code in (0, None):
            return 0
        print(f"失敗しました: {shared._public_reason(exc)}")
        if not isinstance(exc, SystemExit):
            for frame in traceback.extract_tb(exc.__traceback__):
                print(f"  at {Path(frame.filename).name}:{frame.lineno} {frame.name}")
        if not dry_run:
            notice = build_notice(dry_run=False, action="failed", reason=shared._public_reason(exc), sent_count=0, audit_rows=[], profile=MERCARI)
            with_elapsed(notice, shared._elapsed_text(elapsed))
            try:
                _notify(notice)
            except (Exception, SystemExit):
                print("通知に失敗しました。在庫の再送はしません。")
        return EXIT["failed"]


def _closed_today():
    return shared._closed_today()


def _notify(notice: dict) -> None:
    shared._notify(notice)


def _load_client() -> dict:
    from mercari_shops import load_client

    return load_client()


def _fetch_variants(client: dict) -> list[dict]:
    from mercari_products import fetch_page, read_all

    return read_all(lambda after, first: fetch_page(client, after, first))


def _send_batch(client: dict, batch: list[dict]) -> None:
    from mercari_products import send_batch

    send_batch(client, batch)


def _send_one(client: dict, item: dict) -> None:
    from mercari_products import send_one

    send_one(client, item)


def _refuse_send(_items) -> None:
    raise SystemExit("dry-run では更新を送りません。")


if __name__ == "__main__":
    raise SystemExit(main())
