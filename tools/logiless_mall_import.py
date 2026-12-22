"""注残取込（logiless_mall）。ロジレスの受注を API で取り、まだ基幹に無い受注だけを
SalesOrderLine-*.csv にして取込フォルダへ置き、CsvBatchProcessor.Console で基幹へ取り込む。
タスクスケジューラで 15 分ごとに動かす。

    py -3 tools/logiless_mall_import.py --since "2026-12-03 08:00"   初回。この日時以降にロジレスへ登録された受注から取る
    py -3 tools/logiless_mall_import.py                              2 回目から。前回の続きから今の 1 分前までを取る
    py -3 tools/logiless_mall_import.py --dry-run [--since ...]      取得して output/logiless_mall/preview/<日時> へ置くだけ。
                                                                     取り込まず、通知もせず、前回の続きの位置も進めない
    py -3 tools/logiless_mall_import.py --retry 受注コード [受注コード ...]
                                                                     取り損ねた受注を住所待ちの保留に足してから、ふだんの回を動かす。
                                                                     受注コードで読み直し、住所があれば取り込む（基幹にあれば何もしない）

取得範囲（2026-12-03 決定）: 前回うまくいった回の終わり＋1秒 〜 今の 1 分前（ロジレスへの登録日時 created_at）。
日中は手で受注を作ったり、1 つの受注を 2 つに分けたりするので、同じ受注を何度も取り直さない。
1 つの受注を自動で扱うのは、ロジレスに登録された直後の 1 回だけ。
- 失敗した回は位置を進めない（次の回がその分も取り直す。基幹に行がある受注は照合で外れる）
- 取込が終わった CSV は output/logiless_mall/archive/done（失敗は failed）へ移す
- 取込フォルダに CSV が残っていたら、前の回が途中で止まった（毎日 0:10 の再起動など）ということ。
  その回は位置を進めていないので、残った CSV は取り込まずに archive/interrupted へ移し、今回の取り直しに任せる
- 置いた受注は覚えておき、2 時間たっても基幹に受注が無ければ知らせる（SO9610 が作れなかった受注は二度と取らないため）
- CSV にできなかった受注（配送方法が対応表に無いなど）も二度と取らないので、その都度知らせる
- 住所待ちの受注（Amazon の仮注文。郵便番号が空）は CSV に入れずに保留し、毎回受注コードで読み直して、
  住所が入った回で取り込む（2026-12-08 決定）。郵便番号が空だと TW230 に入らず、Console は正常終了のまま黙って捨てるため。
  仮注文は早ければ 1〜2 時間、遅いと 1 週間ほどで解消するので、8 日たっても住所が入らなければ 1 回知らせる（保留は続ける）。
  取消などで取り込めなくなった受注は保留から外して知らせる
- 着日指定が無い受注は、CSV の お届け希望日 に着日を入れる（2026-12-08 担当者の要望。SO9610 はそれを希望納期にする）。
  営業日の 14:00 より前の注文はその日、14:00 以降（ちょうども含む）と休業日（土日・祝日・T007CM休業日）の注文は
  次の営業日に出荷するとして、着日はその翌日（土曜・祝日でもよい）。基準はモールの注文日時（logiless_order_csv.default_arrival_date）
- Amazon の受注は、商品の配送パターン（セラーセントラル）の名前がすべて（メール便）ならネコポス、それ以外は佐川にする
  （2026-12-09 担当者の要望。ロジレスは Amazon をすべて佐川にする）。読めなければ佐川にして知らせる（amazon_ship_pattern）
- 取り込んだ回は、作られた受注のうちネコポスを横浜倉庫（120）・大阪第１倉庫（400）以外に引き当てた明細を、
  取込結果の警告（区分「ネコポス倉庫」）に載せる（2026-12-10 担当者の要望。nekopos_warehouse）
- 取り込んだ回の警告・エラーの行は、注残の警告一覧の SQLite にも残す（2026-12-11。order_warnings_store。
  docs/注残警告一覧_仕様.md）。担当者が画面で消し込む。残せなくても取込は止めず、取込結果に 1 行足す
- 一覧には、入荷予定（発注残）に引き当たった明細（区分「入荷予定」。Chatwork には出さない）、「引当」の行の仕入先・
  当日出荷受付時間・不足数、回ごとの成功と警告の件数も残す（2026-12-22 担当者の要望。order_warning_checks）
- 一覧の未処理の警告（30 日以内）のうち、欠品の解消・受注の削除などで原因が無くなったものは、自動で済みにする
  （2026-12-22。取り込む受注が無い回も。人が「戻す」にした警告には触らない。--dry-run では件数をログに出すだけ）

設定（tools/settings.json。exe のときは exe の横の settings.json）。--dry-run 以外では 3 つとも必須:
    LOGILESS_MALL_INPUT_DIR        取込フォルダ。Console の設定の ロジレス_mall の inputPath と同じにする
    LOGILESS_MALL_CONSOLE_EXE      CsvBatchProcessor.exe（Console 版。担当者の GUI が裏で起動しているもの）。
                                   config/csv_profiles.json と config/tw230_mapping_merge.json がある
                                   フォルダ（exe のフォルダか、その 1 つ上）を作業フォルダにして起動する
    LOGILESS_MALL_CONSOLE_CONFIG   Console に渡すバッチ設定。入力元は ロジレス_mall の 1 つだけにする
                                   （他のモールの取込フォルダを読ませない）。DB の認証情報があるのでサーバーにだけ置く
任意:
    ORDER_WARNINGS_DB              注残の警告一覧の SQLite。無ければ <exe のフォルダ>/data/order_warnings/order_warnings.db
    ORDER_WARNINGS_URL             注残の警告一覧の画面の URL。あれば警告がある取込結果の最後に載せる

通知: 認証フォルダの chatwork_logiless_mall.json（api_token と room_id）の部屋に送る。在庫更新とは別の部屋。
--dry-run 以外では、このファイルが無ければ取り込まずに止まる。
取込結果（SO9610 の成功・警告・エラー）は、休業日（土日・祝日・T007CM休業日）と休業明けの営業日の 8:00 より前は
送らずに state.json にためておき、8:00 以降の最初の回で 1 通にまとめて送る（2026-12-07 決定。未読がたまらないように）。
失敗・CSV にできない受注などの知らせは、休業日でもその場で送る。

サーバーへの置き方と運用: docs/注残取込_サーバー導入手順.md
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from secrets_dir import SETTINGS_PATH, app_root  # noqa: E402

ROOT = app_root()
OUTPUT_DIR = ROOT / "output" / "logiless_mall"
ARCHIVE_DIR = OUTPUT_DIR / "archive"
SETTLE = timedelta(minutes=1)  # 登録の反映待ち。今の 1 分前までを取る
PLACED_CHECK_AFTER = timedelta(hours=2)  # 置いてからこれだけたっても基幹に受注が無ければ知らせる
PLACED_FORGET_AFTER = timedelta(days=7)  # 知らせた後、これだけたったら覚えておくのをやめる
ERROR_RENOTIFY = timedelta(hours=3)  # 同じ失敗はこの間隔でしか知らせない
CONSOLE_TIMEOUT_SECONDS = 10 * 60  # 15 分ごとの次の回より前に終わらせる
ARCHIVE_KEEP = timedelta(days=60)  # archive の CSV はこれより古ければ消す
MALL_PROFILE = "ロジレス_mall"
CHATWORK_FILE = "chatwork_logiless_mall.json"  # 認証フォルダに置く。在庫更新（chatwork.json）とは別の部屋
FILE_PATTERN = "SalesOrderLine*.csv"
EXCLUDE_PREFIXES = ("temp_", "backup_")
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
EXIT = {"ok": 0, "failed": 1}
HOLD_UNTIL = time(8, 0)  # 休業明けの営業日は、この時刻より後の最初の回で、ためた取込結果をまとめて送る
WAITING_NOTIFY_AFTER = timedelta(days=8)  # 住所待ちの保留がこれだけ続いたら知らせる（仮注文は遅いと 1 週間ほどで解消）
# 住所待ちで保留した受注を読み直したとき、取り込んでよい伝票ステータス。ふだんの取得（logiless_orders.DOCUMENT_STATUSES）と同じ
# 入金待ち・引当待ちだけ。出荷待ちは社外倉庫から出す受注で、販売管理では扱わない（2026-12-09 担当者。仮注文が住所の入った
# 後に出荷待ちへ進み、基幹に入ってしまった: 503-4792137-3021453）
WAITING_IMPORTABLE = ("WaitingForPayment", "WaitingForAllocation")
EXTERNAL_WAREHOUSE_STATUS = "WaitingForShipment"
ORDER_WARNINGS_DB = ROOT / "data" / "order_warnings" / "order_warnings.db"  # 注残の警告一覧（settings の ORDER_WARNINGS_DB で変えられる）
SAVE_FAILED_CATEGORY = "一覧保存"


@dataclass
class RunResult:
    status: str = "ok"  # ok / failed
    since: datetime | None = None
    until: datetime | None = None
    fetched: int = 0
    new: int = 0
    exists: int = 0
    rows: int = 0
    replaced_chars: int = 0
    csv_path: Path | None = None
    skipped: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # 置いて 2 時間たっても基幹に受注が無い
    interrupted: list[str] = field(default_factory=list)  # 前の回が途中で止まって残った CSV
    sp_report: "SpReport | None" = None  # 取り込んだ回の SO9610 の結果（GUI の「成功ログ」「警告・エラー」と同じ）
    waiting: int = 0  # 住所待ちで保留している受注の数（この回の後）
    released: list[str] = field(default_factory=list)  # 保留していて、住所が入ったので今回 CSV に入れた受注
    dropped: list[str] = field(default_factory=list)  # 保留していたが、取消などで保留から外した受注（理由つき）
    overdue: list[str] = field(default_factory=list)  # 住所待ちのまま WAITING_NOTIFY_AFTER たった受注
    mail: list[str] = field(default_factory=list)  # Amazon の配送パターンがメール便なので、ネコポスにした受注
    ship_failed: list[str] = field(default_factory=list)  # Amazon の配送パターンを読めず、佐川にした受注（理由つき）
    reason: str = ""


def fetch_range(state: dict, now: datetime, since_arg: datetime | None) -> tuple[datetime, datetime]:
    """今回取る範囲。--since があればそれから、無ければ前回の終わり＋1秒から。今の 1 分前まで。"""
    until = now - SETTLE
    if since_arg is not None:
        since = since_arg
    elif state.get("last_until"):
        since = datetime.strptime(state["last_until"], TIME_FORMAT) + timedelta(seconds=1)
    else:
        raise SystemExit('初回は --since "YYYY-MM-DD HH:MM" で、どの日時以降に登録された受注から取るかを指定してください。')
    if since > until:
        raise SystemExit(f"取得の開始 {since:{TIME_FORMAT}} が終わり {until:{TIME_FORMAT}} より後です。")
    return since, until


def run(
    *,
    now: datetime,
    since: datetime,
    until: datetime,
    input_dir: Path,
    fetch_orders,
    read_states,
    state: dict,
    import_csv=None,
    archive_dir: Path | None = None,
    fetch_held=None,
    closed_day=None,
    ship_method=None,
    check_warehouses=None,
    save_warnings=None,
    find_incoming=None,
    add_suppliers=None,
    save_run=None,
) -> RunResult:
    """1 回分。fetch_orders(since, until)・read_states(codes)・import_csv(path)・fetch_held(codes) は外から渡す（テストで差し替える）。
    import_csv が None（dry-run）なら置くだけで取り込まない。取込に失敗したら SystemExit。state は書き換える。
    fetch_held(codes) は住所待ちで保留した受注を受注コードで読み直し、{受注コード: 受注} を返す（見つからない受注は入れない）。
    check_warehouses(successes) は、この回で作られた受注のうちネコポスを横浜倉庫・大阪第１倉庫以外に引き当てた明細を、
    取込結果の警告の行にして返す（nekopos_warehouse.check）。
    save_warnings(rows, csv_name, now) は取込結果の警告の行を注残の警告一覧に残す（order_warnings_store.save）。
    find_incoming(successes) は入荷予定に引き当たった明細の行、add_suppliers(rows) は「引当」の行に仕入先などを足した写しを返す
    （order_warning_checks）。どちらも一覧にだけ使う。save_run(csv_name, now, 成功の数, 警告の数) は回の件数を残す。"""
    from logiless_order_csv import DOCUMENT_STATUS_NAMES, build_rows, encode_csv, write_atomic
    from logiless_tw230 import split_new

    result = RunResult(since=since, until=until)
    if import_csv is not None:
        # 残っているのは、前の回が取込の途中で止まった CSV。その回は位置を進めていないので、
        # もう一度取り込むと行が二重になりうる。取り込まずに外し、今回の取り直し（照合つき）に任せる
        result.interrupted = [move_to(path, archive_dir / "interrupted").name for path in waiting_files(input_dir)]

    orders = fetch_orders(since, until)
    result.fetched = len(orders)
    waiting: dict = state.setdefault("waiting", {})
    in_range = {order["code"] for order in orders}
    held_codes = [code for code in waiting if code not in in_range]
    held = fetch_held(held_codes) if (held_codes and fetch_held is not None) else {}
    gone: dict[str, str] = {}  # 保留から外す受注と理由
    candidates = list(orders)
    for code in held_codes if fetch_held is not None else []:
        order = held.get(code)
        if order is None:
            gone[code] = "ロジレスに見つかりません"
        elif order.get("document_status") not in WAITING_IMPORTABLE:
            status = order.get("document_status")
            gone[code] = f"伝票ステータスが {DOCUMENT_STATUS_NAMES.get(str(status or ''), status)} になりました"
            if status == EXTERNAL_WAREHOUSE_STATUS:
                gone[code] += "（社外倉庫から出荷する受注なので、基幹には取り込みません）"
        else:
            candidates.append(order)

    placed: dict = state.setdefault("placed", {})
    codes = [order["code"] for order in candidates]
    states = read_states(list(dict.fromkeys(codes + list(placed)))) if (codes or placed) else {}
    new, exists, pending = split_new(candidates, states)
    result.new, result.exists = len(new), len(exists) + len(pending)
    for order in pending:  # 行はあるが受注になっていない（取込が途中で止まったなど）。次の SO9610 を待ち、できなければ知らせる
        placed.setdefault(order["code"], {"placed_at": now.strftime(TIME_FORMAT), "notified": False})

    # 郵便番号が空の受注（Amazon の仮注文）は TW230 に入らず、Console は黙って捨てる。住所が入るまで保留する
    awaiting = [order for order in new if awaits_address(order)]
    ready = [order for order in new if not awaits_address(order)]
    if ship_method is not None:  # Amazon の受注は、商品の配送パターンで配送方法を決める（2026-12-09）
        ready = [apply_ship_pattern(order, ship_method, result) for order in ready]
    rows, result.skipped = build_rows(ready, closed_day, now)  # 着日指定が無い受注に着日を入れる
    result.rows = len(rows)
    if rows:
        payload, result.replaced_chars = encode_csv(rows)
        result.csv_path = write_atomic(input_dir, f"SalesOrderLine-{now:%Y%m%d%H%M%S}.csv", payload)
        if import_csv is not None:
            try:
                result.sp_report = import_csv(result.csv_path)
            except SystemExit:
                result.csv_path = move_to(result.csv_path, archive_dir / "failed")
                raise  # 位置を進めない。次の回が取り直し、行が入った受注は照合で外れる
            result.csv_path = move_to(result.csv_path, archive_dir / "done")
            add_warehouse_warnings(result.sp_report, check_warehouses)
            add_incoming(result.sp_report, find_incoming)
            saved = store_warnings(result.sp_report, save_warnings, result.csv_path.name, now, add_suppliers)
            if saved:  # 一覧に保存できなかったときは、件数も同じ理由で残せない（もう知らせてある）
                store_run(result.sp_report, save_run, result.csv_path.name, now)
        for code in dict.fromkeys(row["受注コード"] for row in rows):
            placed[code] = {"placed_at": now.strftime(TIME_FORMAT), "notified": False}

    # 保留の出し入れは、取込がうまくいった後にする（失敗した回は保留をそのまま残す）
    for order in awaiting:
        waiting.setdefault(order["code"], {"since": now.strftime(TIME_FORMAT), "notified": False})
    result.released = [order["code"] for order in ready if order["code"] in waiting]
    for order in [*ready, *exists, *pending]:  # CSV に入れた（できなかった分は skipped で知らせる）か、基幹にある
        waiting.pop(order["code"], None)
    for code, reason in gone.items():
        waiting.pop(code, None)
        result.dropped.append(f"{code}: {reason}")
    result.overdue = check_waiting(state, now)
    result.waiting = len(waiting)

    result.missing = check_placed(state, states, now)
    state["last_until"] = until.strftime(TIME_FORMAT)
    return result


def add_warehouse_warnings(report: "SpReport | None", check_warehouses) -> None:
    """ネコポスの受注の引当倉庫の警告を取込結果に足す（2026-12-10 担当者の要望）。
    確かめられなくても取込は成功しているので止めず、そのことを警告にする。"""
    if report is None or check_warehouses is None or not report.successes:
        return
    from nekopos_warehouse import failure_row

    try:
        report.warnings.extend(check_warehouses(report.successes))
    except Exception as exc:  # noqa: BLE001 取込のあとなので、どんな失敗でも回は止めない
        report.warnings.append(failure_row(exc))


def add_incoming(report: "SpReport | None", find_incoming) -> None:
    """入荷予定に引き当たった明細を、一覧にだけ出す行として足す（2026-12-22 担当者の要望）。
    確かめられなくても取込は成功しているので止めず、そのことを警告にする。"""
    if report is None or find_incoming is None or not report.successes:
        return
    from order_warning_checks import incoming_failure_row

    try:
        report.list_only.extend(find_incoming(report.successes))
    except Exception as exc:  # noqa: BLE001 取込のあとなので、どんな失敗でも回は止めない
        report.warnings.append(incoming_failure_row(exc))


def store_warnings(report: "SpReport | None", save_warnings, csv_name: str, now: datetime, add_suppliers=None) -> bool:
    """取込結果の警告の行と、一覧にだけ出す行を、注残の警告一覧に残す（2026-12-11。docs/注残警告一覧_仕様.md）。
    残せなくても取込は成功しているので止めず、そのことを取込結果に 1 行足し、False を返す（Chatwork で分かるように）。"""
    if report is None or save_warnings is None:
        return True
    rows = [*report.warnings, *report.list_only]
    if not rows:
        return True
    if add_suppliers is not None:
        try:
            rows = add_suppliers(rows)
        except Exception as exc:  # noqa: BLE001 仕入先は目安なので、読めなければ空のまま保存する
            report.supplier_error = type(exc).__name__
    try:
        save_warnings(rows, csv_name, now)
    except Exception as exc:  # noqa: BLE001 取込のあとなので、どんな失敗でも回は止めない
        report.warnings.append(_save_failed_row("注残の警告の一覧に保存できませんでした", exc, "この回の警告は一覧に載りません。"))
        return False
    return True


def store_run(report: "SpReport | None", save_run, csv_name: str, now: datetime) -> None:
    """取り込んだ回の成功・警告の件数を残す。警告の数は Chatwork の取込結果と同じ（入荷予定は数えない）。"""
    if report is None or save_run is None:
        return
    try:
        save_run(csv_name, now, len(report.successes), len(report.warnings))
    except Exception as exc:  # noqa: BLE001 取込のあとなので、どんな失敗でも回は止めない
        report.warnings.append(_save_failed_row("取込の件数を保存できませんでした", exc, "この回は画面の成功件数に入りません。"))


def resolve_warnings(cursor, db_path: Path, now: datetime, *, dry_run: bool, log) -> None:
    """原因が解消した警告を自動で済みにする（docs/注残警告一覧_仕様.md「自動の消し込み」）。
    できなくても取込の結果は変えない。ログに書くだけで、次の回にやり直す。"""
    from order_warning_checks import KEEP_WATCH, resolved
    from order_warnings_store import auto_resolve, open_rows

    try:
        rows = open_rows(db_path, now - KEEP_WATCH)
        reasons = resolved(cursor, rows, now)
        if dry_run:
            log.write(f"自動の消し込み（dry-run なので書かない）: 未処理 {len(rows)} 行のうち {len(reasons)} 行が対象")
            for row in rows:
                if row["id"] in reasons:
                    log.write(f"  ID {row['id']} {row['category']} 受注 {row['order_no'] or '-'} 明細 {row['line_no'] or '-'}: {reasons[row['id']]}")
        else:
            log.write(f"自動の消し込み: 未処理 {len(rows)} 行のうち {auto_resolve(db_path, reasons, now)} 行を済みにしました。")
    except Exception as exc:  # noqa: BLE001 取込は成功しているので、どんな失敗でも回は止めない
        log.write(f"自動の消し込みができませんでした（{type(exc).__name__}）。次の回にやり直します。")


def _save_failed_row(what: str, exc: BaseException, result: str) -> dict:
    return {
        "区分": SAVE_FAILED_CATEGORY,
        "受注番号": "",
        "注文番号": "-",
        "明細番号": "",
        "WebCD": "",
        "内容": f"{what}（{type(exc).__name__}: {str(exc)[:200]}）。{result}",
    }


def apply_ship_pattern(order: dict, ship_method, result: RunResult) -> dict:
    """Amazon の受注の配送方法を、商品の配送パターンから決めた値に置き換える。読めなければ佐川（宅配便）にして知らせる。
    ship_method(注文番号) は (配送方法, 商品ごとの配送パターン名) を返す（amazon_ship_pattern.ShipPatterns.method_for）。"""
    from amazon_ship_pattern import MAIL_METHOD, PARCEL_METHOD, is_amazon

    code = order["code"]
    if not is_amazon(code):
        return order
    try:
        method, _ = ship_method(code)
    except (Exception, SystemExit) as exc:
        method = PARCEL_METHOD
        result.ship_failed.append(f"{code}: {_public_reason(exc)[:200]}")
    if method == MAIL_METHOD:
        result.mail.append(code)
    return {**order, "delivery_method": method}


def awaits_address(order: dict) -> bool:
    """住所がまだ届いていない受注。Amazon の仮注文は、お届け先が「Amazon.co.jp 仮注文」で郵便番号が空。"""
    return not str(order.get("recipient_post_code") or "").strip()


def check_waiting(state: dict, now: datetime) -> list[str]:
    """住所待ちのまま WAITING_NOTIFY_AFTER たった受注を 1 回だけ返す。保留は続ける（住所が入れば取り込む）。"""
    overdue = []
    for code, info in (state.get("waiting") or {}).items():
        if not info.get("notified") and now - datetime.strptime(info["since"], TIME_FORMAT) >= WAITING_NOTIFY_AFTER:
            overdue.append(code)
            info["notified"] = True
    return overdue


def add_retry(state: dict, codes: list[str], now: datetime) -> None:
    """--retry の受注を住所待ちの保留に足す。次の取込で受注コードで読み直し、住所があれば取り込む。"""
    waiting: dict = state.setdefault("waiting", {})
    for code in codes:
        waiting.setdefault(code, {"since": now.strftime(TIME_FORMAT), "notified": False})


def parse_retry(args: list[str]) -> list[str]:
    """--retry の後ろの受注コード（次の -- で始まる引数まで）。"""
    if "--retry" not in args:
        return []
    codes = []
    for arg in args[args.index("--retry") + 1:]:
        if arg.startswith("--"):
            break
        codes.append(arg.strip())
    codes = [code for code in codes if code]
    if not codes:
        raise SystemExit("--retry の後ろに受注コードを書いてください（空白区切りで複数可）。")
    return codes


def move_to(path: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / path.name
    if target.exists():
        target = folder / f"{path.stem}_{datetime.now():%H%M%S%f}{path.suffix}"
    path.replace(target)
    return target


def prune_archive(archive_dir: Path, now: datetime) -> None:
    if not archive_dir.exists():
        return
    limit = (now - ARCHIVE_KEEP).timestamp()
    for path in archive_dir.glob("*/*.csv"):
        try:
            if path.stat().st_mtime < limit:
                path.unlink()
        except OSError:
            pass


CONSOLE_NEEDS = ("config/csv_profiles.json", "config/tw230_mapping_merge.json")


def console_workdir(exe: Path) -> Path:
    """Console を起動するときの作業フォルダ。Console は変換プロファイルと TW230 の対応表を
    作業フォルダからの相対パス（config\\...）で探す。担当者の PC と同じ「ツール\\bin\\CsvBatchProcessor.exe ＋
    ツール\\config\\」の置き方ならツールのフォルダ、exe の横に config\\ があれば exe のフォルダ。"""
    for folder in (exe.parent, exe.parent.parent):
        if all((folder / name).is_file() for name in CONSOLE_NEEDS):
            return folder
    raise SystemExit(f"CsvBatchProcessor の {' と '.join(CONSOLE_NEEDS)} が、{exe.parent} にもその 1 つ上にもありません。")


def console_importer(exe: Path, config: Path, log, workdir: Path | None = None, timeout: int = CONSOLE_TIMEOUT_SECONDS, runner=subprocess.run):
    """CsvBatchProcessor（Console 版）で取込フォルダを取り込む関数を返す。失敗は SystemExit。"""
    workdir = exe.parent if workdir is None else workdir

    def import_csv(csv_path: Path) -> "SpReport":
        command = [str(exe), "--config", str(config)]
        try:
            # stdin を空にして、確認の入力待ちで止まらないようにする
            done = runner(command, cwd=str(workdir), stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise SystemExit(f"CsvBatchProcessor が {timeout // 60} 分で終わらなかったので止めました: {csv_path.name}")
        except OSError as exc:
            raise SystemExit(f"CsvBatchProcessor を起動できません: {exc}")
        output = mask_secrets(decode_output((done.stdout or b"") + (done.stderr or b"")))
        log.write(f"console {csv_path.name} 終了コード {done.returncode}\n{output}")
        if done.returncode != 0:
            raise SystemExit(f"CsvBatchProcessor が失敗しました（終了コード {done.returncode}）: {last_error_line(output)}")
        return parse_sp_results(output)

    return import_csv


SP_HEADERS = ("区分,受注番号,注文番号,明細番号,WebCD,内容", "区分,受注番号,注文番号,明細数", "区分,注文番号,明細番号,WebCD,内容")
SP_COLUMNS = ["区分", "受注番号", "注文番号", "明細番号", "WebCD", "内容"]
REPORT_LIST_LIMIT = 20  # 投稿の本文に並べる警告・エラーの行数。超えた分は添付の CSV で見る


@dataclass
class SpReport:
    """SO9610 が PRINT で出す結果。GUI の「✅ 成功ログ」と「⚠️ 警告・エラー」のタブと同じ分け方。"""

    successes: list[dict] = field(default_factory=list)  # 受注番号・注文番号・明細数
    warnings: list[dict] = field(default_factory=list)  # 区分・受注番号・注文番号・明細番号・WebCD・内容
    list_only: list[dict] = field(default_factory=list)  # 注残の警告一覧にだけ出す行（入荷予定）。Chatwork には出さない
    supplier_error: str = ""  # 仕入先を読めなかった理由。警告は仕入先なしで保存する


def parse_sp_results(output: str) -> SpReport:
    """Console の出力から SO9610 の結果行を拾う（GUI の CSV 結果の読み方に合わせる）。
    成功は「成功,受注番号,注文番号,明細数」、それ以外は「区分,受注番号,注文番号,明細番号,WebCD,内容」。
    Console は同じ結果を「 | 」区切りでもう一度出すが、そちらは読まない。"""
    report = SpReport()
    seen: set[tuple] = set()
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line in SP_HEADERS or " | " in line:
            continue
        parts = line.split(",", 5)
        category = parts[0]
        if not category or len(category) > 20 or re.search(r"[\s:：=\[\]]", category):
            continue
        if category == "成功" and len(parts) == 4 and parts[1].isdigit() and parts[3].isdigit():
            row = {"受注番号": parts[1], "注文番号": parts[2], "明細数": parts[3]}
            target = report.successes
        elif len(parts) == 6 and (parts[1] == "" or parts[1].isdigit()) and parts[2]:
            row = dict(zip(SP_COLUMNS, parts))
            target = report.warnings
        else:
            continue
        key = (category, *row.values())
        if key not in seen:
            seen.add(key)
            target.append(row)
    return report


def build_import_report(result: RunResult, list_url: str = "") -> dict | None:
    """取り込んだ回の結果を、GUI の画面と同じ中身で Chatwork に出す（CSV 付き）。"""
    report = result.sp_report
    if report is None:
        return None
    name = result.csv_path.name if result.csv_path else ""
    title = f"注残取込（ロジレス_mall）の取込結果: 成功 {len(report.successes)} 件／警告・エラー {len(report.warnings)} 件（{name}）"
    message = _report_message(title, report)
    if not report.successes and not report.warnings:
        message += "\nSO9610 の結果行が出力にありませんでした。ログの console の行を確認してください。"
    message += _list_line(report, list_url)
    return {"message": message, "csv": report_csv(report), "filename": f"so9610_result_{Path(name).stem or 'run'}.csv"}


def _list_line(report: SpReport, list_url: str) -> str:
    """警告があれば、消し込みの画面の URL を最後に載せる（設定 ORDER_WARNINGS_URL があるときだけ）。"""
    return f"\n\n警告の一覧（処理したら消し込み）: {list_url}" if (list_url and report.warnings) else ""


def _report_message(title: str, report: SpReport) -> str:
    lines = [title]
    if report.warnings:
        lines.append("")
        lines.append("【警告・エラー】区分 / 受注番号 / 注文番号 / 明細番号 / WebCD / 内容")
        for row in report.warnings[:REPORT_LIST_LIMIT]:
            lines.append(" / ".join(row[column] or "-" for column in SP_COLUMNS))
        if len(report.warnings) > REPORT_LIST_LIMIT:
            lines.append(f"ほか {len(report.warnings) - REPORT_LIST_LIMIT} 件は添付の CSV")
    if report.successes:
        lines.append("")
        lines.append("【成功】受注番号 / 注文番号 / 明細数")
        for row in report.successes[:REPORT_LIST_LIMIT]:
            lines.append(f"{row['受注番号']} / {row['注文番号']} / {row['明細数']}")
        if len(report.successes) > REPORT_LIST_LIMIT:
            lines.append(f"ほか {len(report.successes) - REPORT_LIST_LIMIT} 件は添付の CSV")
    return "\n".join(lines)


def holding_reports(now: datetime, closed) -> bool:
    """取込結果をためておく時間か。休業日と、休業明けの営業日の HOLD_UNTIL より前。closed(day) は休業日なら True。"""
    if closed(now.date()):
        return True
    return now.time() < HOLD_UNTIL and closed(now.date() - timedelta(days=1))


def route_report(
    state: dict, result: RunResult, now: datetime, *, holding: bool, list_url: str = ""
) -> tuple[dict | None, bool]:
    """今回の取込結果を、送る（通知を返す）か、ためる（state に足す）か決める。
    ためた分があって、ためる時間が終わっていれば、今回の分も足して 1 通にまとめる（2 つ目が True）。
    ためた分は、送れてから forget_held で消す。"""
    held = state.get("held_reports") or []
    entry = None
    if result.sp_report is not None:
        entry = {
            "at": now.strftime(TIME_FORMAT),
            "csv": result.csv_path.name if result.csv_path else "",
            "successes": result.sp_report.successes,
            "warnings": result.sp_report.warnings,
        }
    if holding:
        if entry is not None:
            state["held_reports"] = [*held, entry]
        return None, False
    if not held:
        return build_import_report(result, list_url), False
    return build_held_report([*held, *([entry] if entry else [])], list_url), True


def forget_held(state: dict) -> None:
    state.pop("held_reports", None)


def build_held_report(entries: list[dict], list_url: str = "") -> dict:
    """ためた回の取込結果を 1 通にする。CSV は 1 回分の取込結果と同じ 6 列。"""
    report = SpReport(
        successes=[row for entry in entries for row in entry["successes"]],
        warnings=[row for entry in entries for row in entry["warnings"]],
    )
    first, last = (datetime.strptime(entries[i]["at"], TIME_FORMAT) for i in (0, -1))
    title = (
        f"注残取込（ロジレス_mall）の取込結果（休業日の分のまとめ）: {first:%Y-%m-%d %H:%M} 〜 {last:%Y-%m-%d %H:%M} の {len(entries)} 回 / "
        f"成功 {len(report.successes)} 件／警告・エラー {len(report.warnings)} 件"
    )
    message = _report_message(title, report)
    empty = sum(1 for entry in entries if not entry["successes"] and not entry["warnings"])
    if empty:
        message += f"\nSO9610 の結果行が出力に無かった回が {empty} 回あります。ログの console の行を確認してください。"
    message += _list_line(report, list_url)
    return {"message": message, "csv": report_csv(report), "filename": f"so9610_result_held_{first:%Y%m%d_%H%M}-{last:%Y%m%d_%H%M}.csv"}


def report_closed_checker(cursor, log):
    """休業日かどうか。土日・祝日は日付だけで決め、会社休業日は基幹の T007CM休業日 を読む。
    読めなければ営業日として扱う（通知が遅れるより、ためずに送るほうがよい）。"""
    from business_day import closed_reason, read_closed

    known: dict[date, bool] = {}  # 着日の計算で同じ日を何度も聞くので、1 回の中では覚えておく

    def company_closed(day: date) -> bool:
        if cursor is None:
            return False
        if day not in known:
            try:
                known[day] = read_closed(cursor, day)
            except Exception as exc:
                log.write(f"休業日（T007CM休業日）を読めなかったので、営業日として扱います: {type(exc).__name__}")
                known[day] = False
        return known[day]

    return lambda day: closed_reason(day, company_closed) is not None


def report_csv(report: SpReport) -> bytes:
    """GUI の「警告・エラーCSV」と同じ 6 列。成功の行も同じ列にそろえ、明細数は内容に入れる。"""
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(SP_COLUMNS)
    for row in report.warnings:
        writer.writerow([row[column] for column in SP_COLUMNS])
    for row in report.successes:
        writer.writerow(["成功", row["受注番号"], row["注文番号"], "", "", f"明細数 {row['明細数']}"])
    return buffer.getvalue().encode("utf-8-sig")


def decode_output(data: bytes) -> str:
    for encoding in ("utf-8", "cp932"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="replace")


def mask_secrets(text: str) -> str:
    return re.sub(r"(?i)((?:password|pwd)\s*=)[^;\"\s]*", r"\1***", text)


def last_error_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    errors = [line for line in lines if re.search(r"(?i)error|fail|エラー|失敗|例外", line)]
    return (errors or lines or ["出力なし"])[-1][:300]


def check_console_config(config_path: Path, input_dir: Path) -> None:
    """Console の設定が、この取込フォルダの ロジレス_mall だけを読むことを確かめる。
    他のモールの入力元が入っていると、担当者が手で置いた CSV まで 15 分ごとに取り込んでしまう。"""
    try:
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        # 位置と理由だけを出す。中身（接続文字列）は出さない。
        raise SystemExit(f"Console の設定が JSON として読めません: {config_path}（{exc.lineno} 行 {exc.colno} 文字目: {exc.msg}）")
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Console の設定が読めません: {config_path} ({type(exc).__name__})")
    sources = config.get("inputSources") or []
    names = [source.get("profileName") for source in sources]
    if names != [MALL_PROFILE] or config.get("inputFolders"):
        raise SystemExit(f"Console の設定の入力元は {MALL_PROFILE} の 1 つだけにしてください: {config_path}（今は {names}）")
    configured = Path(sources[0].get("inputPath") or "")
    if os.path.normcase(os.path.abspath(configured)) != os.path.normcase(os.path.abspath(input_dir)):
        raise SystemExit(f"Console の設定の inputPath（{configured}）が LOGILESS_MALL_INPUT_DIR（{input_dir}）と違います。")
    if not (config.get("tw230Config") or {}).get("enabled"):
        raise SystemExit(f"Console の設定で tw230Config が有効になっていません（基幹へ入りません）: {config_path}")


def check_placed(state: dict, states: dict, now: datetime) -> list[str]:
    """置いた受注のうち、基幹に受注ができたものは忘れ、2 時間たっても無いものを 1 回だけ返す。"""
    placed: dict = state.setdefault("placed", {})
    missing = []
    from logiless_tw230 import DONE, EXISTS

    for code, info in list(placed.items()):
        if states.get(code) in (DONE, EXISTS):  # SP 未処理（行だけある）はまだ忘れない。SP が作れずに行を消すことがある
            del placed[code]
            continue
        age = now - datetime.strptime(info["placed_at"], TIME_FORMAT)
        if age >= PLACED_CHECK_AFTER and not info.get("notified"):
            missing.append(code)
            info["notified"] = True
        elif info.get("notified") and age >= PLACED_FORGET_AFTER:
            del placed[code]
    return missing


def base_orders_since(state: dict, since: datetime) -> datetime:
    """基幹の受注（T610）を何日から読むか。取得の開始と、追跡中で一番古く置いた受注の早い方の前日。受注日は日付だけなので 0 時にする。"""
    oldest = since
    for info in (state.get("placed") or {}).values():
        oldest = min(oldest, datetime.strptime(info["placed_at"], TIME_FORMAT))
    for info in (state.get("waiting") or {}).values():  # 住所待ちの受注も、手で作られていないか基幹を見る
        oldest = min(oldest, datetime.strptime(info["since"], TIME_FORMAT))
    return (oldest - timedelta(days=1)).replace(hour=0, minute=0, second=0)


def waiting_files(folder: Path) -> list[Path]:
    if not folder.exists():
        return []
    files = [path for path in folder.glob(FILE_PATTERN) if not path.name.startswith(EXCLUDE_PREFIXES)]
    return sorted(files, key=lambda path: path.stat().st_mtime)


def build_notices(result: RunResult, state: dict, now: datetime) -> list[str]:
    """Chatwork に出す文面。同じ失敗を 15 分ごとに流さない。state を書き換える。"""
    notices: list[str] = []
    error = state.get("error")
    if result.status == "failed":
        last = datetime.strptime(error["notified_at"], TIME_FORMAT) if error else None
        if not error or error.get("message") != result.reason or now - last >= ERROR_RENOTIFY:
            notices.append(f"注残取込（ロジレス_mall）が失敗しました。15分ごとに再試行し、取れなかった分は次の回で取ります。理由: {result.reason}")
            state["error"] = {"message": result.reason, "since": (error or {}).get("since") or now.strftime(TIME_FORMAT), "notified_at": now.strftime(TIME_FORMAT)}
        return notices
    if error:
        notices.append(f"注残取込（ロジレス_mall）が復旧しました（{error.get('since')} から失敗していました）。")
        state.pop("error", None)
    if result.skipped:
        notices.append("注残取込（ロジレス_mall）: CSV にできなかった受注があります。自動では取り直さないので、手で受注を作ってください。\n" + "\n".join(result.skipped))
    if result.missing:
        notices.append(
            f"注残取込（ロジレス_mall）: CSV に入れてから {int(PLACED_CHECK_AFTER.total_seconds() // 3600)} 時間たっても、基幹に受注が無い受注があります。"
            "取込の失敗や商品の未登録を確認してください。自動では取り直しません。\n" + "\n".join(result.missing)
        )
    if result.overdue:
        notices.append(
            f"注残取込（ロジレス_mall）: 住所が入らない（仮注文の）まま {WAITING_NOTIFY_AFTER.days} 日たった受注があります。"
            "ロジレスで状態を確認してください。保留は続け、住所が入れば取り込みます。\n" + "\n".join(result.overdue)
        )
    if result.dropped:
        notices.append(
            "注残取込（ロジレス_mall）: 住所待ちで保留していた受注を、保留から外しました。取り込んでいません。\n" + "\n".join(result.dropped)
        )
    if result.ship_failed:
        notices.append(
            "注残取込（ロジレス_mall）: Amazon の商品の配送パターン（メール便／宅配便）を読めなかったので、宅配便（佐川）で取り込みました。"
            "メール便の商品なら、基幹で運送便をネコポスに直してください。\n" + "\n".join(result.ship_failed)
        )
    if result.replaced_chars:
        notices.append(f"注残取込（ロジレス_mall）: CP932 に無い文字 {result.replaced_chars} 文字を ? にしました。{result.csv_path.name if result.csv_path else ''}")
    return notices


SETTING_KEYS = {
    "input_dir": "LOGILESS_MALL_INPUT_DIR",
    "console_exe": "LOGILESS_MALL_CONSOLE_EXE",
    "console_config": "LOGILESS_MALL_CONSOLE_CONFIG",
}


def load_settings(path: Path = SETTINGS_PATH) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8")) if Path(path).exists() else {}
    return {name: str(data.get(key) or "").strip() for name, key in SETTING_KEYS.items()}


def warning_settings(path: Path = SETTINGS_PATH) -> tuple[Path, str]:
    """注残の警告一覧の SQLite と画面の URL（どちらも任意）。"""
    data = json.loads(Path(path).read_text(encoding="utf-8")) if Path(path).exists() else {}
    db = str(data.get("ORDER_WARNINGS_DB") or "").strip()
    return (Path(db) if db else ORDER_WARNINGS_DB), str(data.get("ORDER_WARNINGS_URL") or "").strip()


def resolve_import(settings: dict) -> tuple[Path, Path, Path, Path]:
    """本番の回に要るもの（取込フォルダ・Console・その設定・作業フォルダ）を確かめて返す。"""
    for name, key in SETTING_KEYS.items():
        if not settings.get(name):
            raise SystemExit(f"settings.json に {key} がありません。")
    input_dir, exe, config = (Path(settings[name]) for name in ("input_dir", "console_exe", "console_config"))
    if not input_dir.is_dir():
        raise SystemExit(f"取込フォルダがありません: {input_dir}")
    if not exe.is_file():
        raise SystemExit(f"CsvBatchProcessor.exe がありません: {exe}")
    check_console_config(config, input_dir)
    return input_dir, exe, config, console_workdir(exe)


def parse_since(args: list[str]) -> datetime | None:
    if "--since" not in args:
        return None
    index = args.index("--since")
    text = args[index + 1].strip() if index + 1 < len(args) else ""
    for fmt in (TIME_FORMAT, "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    raise SystemExit(f'--since は "YYYY-MM-DD HH:MM" の形で指定してください: {text!r}')


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        raise SystemExit(f"状態ファイルが読めません。中身を確認してください: {path}")


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    from logiless_api import file_lock

    log = _Log(OUTPUT_DIR / "logs" / f"logiless_mall_{datetime.now():%Y%m%d}.log")
    try:
        with file_lock(OUTPUT_DIR / "run.lock", timeout=0):
            log.write(f"start {datetime.now():{TIME_FORMAT}} args {' '.join(args)}")
            code = _main(args, log)
            log.write(f"exit {code}")
            return code
    except SystemExit as exc:
        if isinstance(exc.code, str) and exc.code.startswith("ロックを取れませんでした"):
            log.write(f"{datetime.now():{TIME_FORMAT}} 前の回がまだ動いているので、今回は何もしません。")
            return EXIT["ok"]
        raise


def _main(args: list[str], log) -> int:
    dry_run = "--dry-run" in args
    now = datetime.now().replace(microsecond=0)
    state_path = OUTPUT_DIR / "state.json"
    connection = None
    cursor = None
    holding = False
    state: dict = {}
    loaded = False  # 状態ファイルを読めなかったときは書き戻さない（前回の続きの位置を消さない）
    list_url = ""
    try:
        state = load_state(state_path)
        loaded = True
        since, until = fetch_range(state, now, parse_since(args))
        retry = parse_retry(args)
        if dry_run:
            state = json.loads(json.dumps(state))  # dry-run は書き戻さない
        if retry:
            add_retry(state, retry, now)
            log.write(f"住所待ちの保留に足しました: {', '.join(retry)}")
        import_csv = None
        save_warnings = None
        save_run = None
        if dry_run:
            input_dir = OUTPUT_DIR / "preview" / f"{now:%Y%m%d_%H%M%S}"
        else:
            input_dir, exe, console_config, workdir = resolve_import(load_settings())
            chatwork_config()  # 通知先が無いまま取り込むと「手で受注を作って」が届かないので、先に止める
            import_csv = console_importer(exe, console_config, log, workdir)
            warnings_db, list_url = warning_settings()
            from order_warnings_store import save as save_order_warnings, save_run as save_import_run

            save_warnings = lambda rows, csv_name, at: save_order_warnings(warnings_db, rows, csv_name, at)  # noqa: E731
            save_run = lambda csv_name, at, ok, ng: save_import_run(warnings_db, csv_name, at, ok, ng)  # noqa: E731
            prune_archive(ARCHIVE_DIR, now)

        from logiless_api import api_get, load_store, refresh_access_token
        from logiless_orders import fetch_orders, fetch_orders_by_code
        from logiless_tw230 import read_states
        from nekopos_warehouse import check as nekopos_check
        from order_warning_checks import add_suppliers, incoming
        from ship_source import connect
        from wholesale_stock import load_config, redact

        store = load_store()
        config = load_config()
        try:
            connection = connect(config)
            cursor = connection.cursor()
        except Exception as exc:
            raise SystemExit("販売管理に接続できません: " + redact(str(exc), config)) from exc
        orders_since = base_orders_since(state, since)
        result = run(
            now=now,
            since=since,
            until=until,
            input_dir=input_dir,
            fetch_orders=lambda s, u: fetch_orders(store, api_get, refresh_access_token, since=s, until=u),
            read_states=lambda codes: read_states(cursor, codes, orders_since),
            state=state,
            import_csv=import_csv,
            archive_dir=ARCHIVE_DIR,
            fetch_held=lambda codes: fetch_orders_by_code(store, api_get, refresh_access_token, codes),
            closed_day=report_closed_checker(cursor, log),
            ship_method=amazon_ship_method(),
            check_warehouses=lambda successes: nekopos_check(cursor, successes),
            save_warnings=save_warnings,
            find_incoming=lambda successes: incoming(cursor, successes),
            add_suppliers=lambda rows: add_suppliers(cursor, rows),
            save_run=save_run,
        )
        resolve_warnings(cursor, warning_settings()[0], now, dry_run=dry_run, log=log)
    except (Exception, SystemExit) as exc:
        result = RunResult(status="failed", reason=_public_reason(exc))
        if not isinstance(exc, SystemExit):
            log.write(traceback.format_exc())
    finally:
        if not dry_run:
            holding = holding_reports(now, report_closed_checker(cursor, log))
        if connection is not None:
            connection.close()

    log.write(_summary(result))
    notices = [{"message": text, "csv": None, "filename": None} for text in build_notices(result, state, now)]
    report, released = route_report(state, result, now, holding=holding, list_url=list_url)
    if holding and result.sp_report is not None:
        log.write(
            f"取込結果は休業日の分としてためました（{len(state.get('held_reports') or [])} 回分）。"
            f"休業明けの営業日の {HOLD_UNTIL:%H:%M} 以降にまとめて送ります。"
        )
    if report is not None:
        notices.insert(0, report)
    for notice in notices:
        log.write("notice " + notice["message"])
    if not dry_run:
        delivered = _deliver(notices, log)
        if released and delivered:
            forget_held(state)
        if loaded:
            save_state(state_path, state)
    return EXIT["failed"] if result.status == "failed" else EXIT["ok"]


def amazon_ship_method():
    """Amazon の配送パターンを読む関数。Amazon の受注が来たときに初めて認証する（来ない回は Amazon に接続しない）。"""
    patterns = None

    def method_for(order_id: str):
        nonlocal patterns
        if patterns is None:
            from amazon_ship_pattern import make_patterns

            patterns = make_patterns()
        return patterns.method_for(order_id)

    return method_for


def _summary(result: RunResult) -> str:
    if result.status == "failed":
        return f"失敗: {result.reason}"
    span = f"{result.since:{TIME_FORMAT}} 〜 {result.until:{TIME_FORMAT}}"
    placed = f"CSV {result.csv_path}（{result.rows} 行）" if result.csv_path else "新しい受注なし（CSV は置かない）"
    interrupted = f" 途中で止まった前の回の CSV を外しました: {', '.join(result.interrupted)}" if result.interrupted else ""
    released = f" 住所が入ったので取り込む: {', '.join(result.released)}" if result.released else ""
    report = result.sp_report
    incoming = f" 入荷予定 {len(report.list_only)} 行を一覧に足しました。" if report and report.list_only else ""
    supplier = f" 仕入先を読めませんでした: {report.supplier_error}" if report and report.supplier_error else ""
    return (
        f"登録 {span} / 取得 {result.fetched} 件 / 新規 {result.new} 件 / 基幹にあり {result.exists} 件 / "
        f"CSV にできない {len(result.skipped)} 件 / 2時間たっても基幹に無い {len(result.missing)} 件 / "
        f"住所待ちで保留 {result.waiting} 件 / Amazon メール便（ネコポス） {len(result.mail)} 件 / "
        f"Amazon 配送パターン読めず {len(result.ship_failed)} 件。{placed}{released}{interrupted}{incoming}{supplier}"
    )


def chatwork_path() -> Path:
    from secrets_dir import config_path

    return config_path(CHATWORK_FILE)


def chatwork_config(path: Path | None = None) -> dict:
    """注残取込用の Chatwork の部屋（在庫更新の chatwork.json とは別）。無ければ SystemExit。"""
    from notify_chatwork import load_config

    return load_config(chatwork_path() if path is None else path)


def _deliver(notices: list[dict], log) -> bool:
    """全部送れたら True。送れなかったときは、ためた取込結果を消さずに次の回で送り直す。"""
    if not notices:
        return True
    try:
        from notify_chatwork import post_chatwork

        config = chatwork_config()
        for notice in notices:
            post_chatwork(config, notice)
        return True
    except (Exception, SystemExit) as exc:  # 通知の失敗で、取込の結果は変えない
        log.write(f"通知に失敗しました: {_public_reason(exc)}")
        return False


def _public_reason(exc: BaseException) -> str:
    if isinstance(exc, SystemExit):
        return str(exc.code)
    return f"{type(exc).__name__}: {exc}"


class _Log:
    """画面と日ごとのログファイルの両方に書く。15 分ごとに動くので、1 日 1 ファイルに追記する。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, text: str) -> None:
        print(text)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            bom = "" if self.path.exists() else "﻿"  # メモ帳で文字化けしないよう、新しいファイルにだけ付ける
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(bom + text + "\n")
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
