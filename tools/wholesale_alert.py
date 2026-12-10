"""卸在庫・緊急発注チェックの入口。

ファイルを渡さないときは、販売管理（VO0507在庫出力・発注残）と Amazon の注文レポートから読み、SQLite に残す。
ファイルを渡したとき（--stock-file と --orders-file）は、現行 HTML と同じ計算をして CSV を書くだけ（突合せ用）。
成功したら配信フォルダ（settings.json の WHOLESALE_ALERT_WEB_DIR）に JSON を書き、Chatwork に件数を送る。
失敗したら status.json だけを失敗にし、理由を送る。--dry-run とファイル入力では、保存・配信・通知をしない。
仕様: docs/卸在庫チェック_仕様.md

例:
  py -3 tools/wholesale_alert.py --dry-run
  py -3 tools/wholesale_alert.py --backfill 90
  py -3 tools/wholesale_alert.py --stock-file 定番在庫.xls --orders-file 注文.txt --end 2026-12-08
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
from datetime import date, datetime
from pathlib import Path

import alert_publish
import alert_store
from alert_export import detail_rows, simple_rows, to_csv, unknown_rows
from alert_files import JST, InputError, read_orders_file, read_stock_file
from alert_rules import RULE_VERSION, URGENT_DAYS, add_order_status, date_shift, evaluate, order_counts
from secrets_dir import SETTINGS_PATH, app_root, config_path

REFETCH_DAYS = 14  # 毎回 Amazon から取り直す日数。あとから入るキャンセルを反映するため
SHORT_DAYS = 3  # 直近の急増を見る日数（alert_rules.evaluate と同じ）
CHATWORK_FILE = "chatwork_wholesale_alert.json"  # 認証フォルダに置く。無ければ通知しない
DEFAULTS = {"days": 7, "target": 7, "share": 50}


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="卸在庫・緊急発注チェック")
    parser.add_argument("--stock-file", type=Path, help="定番在庫（.xls、または A〜J 列の CSV／TSV）")
    parser.add_argument("--orders-file", type=Path, help="Amazon の注文レポート（.txt／.csv）")
    parser.add_argument("--end", help="ファイル入力の集計終了日 YYYY-MM-DD。省略時は注文の最終日と昨日の早い方")
    parser.add_argument("--stock-date", help="ファイル入力の在庫取得日 YYYY-MM-DD。省略時は今日")
    parser.add_argument("--days", type=int, help="集計日数 1〜90。省略時は settings.json の WHOLESALE_ALERT_PARAMS、無ければ 7")
    parser.add_argument("--target", type=int, help="確保目標日数 5〜90。省略時は同じく settings.json、無ければ 7")
    parser.add_argument("--share", type=int, help="横浜の想定販売配分（%%）1〜99。省略時は同じく settings.json、無ければ 50")
    parser.add_argument("--out", type=Path, help="CSV の出力先。省略時は output/wholesale_alert/<日時>")
    parser.add_argument("--dry-run", action="store_true", help="SQLite・配信・通知に書かない（CSV は出す）")
    parser.add_argument("--force", action="store_true", help="休業日でも動かす")
    parser.add_argument("--backfill", type=int, help="Amazon の販売を、昨日までの N 日分取り直す（30 日ずつに分けて取る）")
    parser.add_argument("--db", type=Path, help="SQLite のファイル。省略時は data/wholesale_alert.db")
    parser.add_argument("--web-dir", type=Path, help="配信フォルダ。省略時は settings.json の WHOLESALE_ALERT_WEB_DIR")
    parser.add_argument("--today", help=argparse.SUPPRESS)  # テスト用。今日の日付を固定する
    args = parser.parse_args(argv)
    args.settings = load_settings()
    params = args.settings["params"]
    for key in DEFAULTS:
        if getattr(args, key) is None:
            setattr(args, key, params[key])
    return args


def load_settings(path: Path | None = None) -> dict:
    """settings.json の WHOLESALE_ALERT_*。無いキーは既定値にする。"""
    path = SETTINGS_PATH if path is None else path
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    raw = data.get("WHOLESALE_ALERT_PARAMS") or {}
    params = {
        "days": int(raw.get("days", DEFAULTS["days"])),
        "target": int(raw.get("target_days", DEFAULTS["target"])),
        "share": int(raw.get("yokohama_percent", DEFAULTS["share"])),
    }
    web_dir = str(data.get("WHOLESALE_ALERT_WEB_DIR") or "").strip()
    return {
        "web_dir": Path(web_dir) if web_dir else app_root() / "wholesale_alert_web",
        "url": str(data.get("WHOLESALE_ALERT_URL") or "").strip(),
        "params": params,
        "cart": data.get("CART_PROFIT_SETTINGS") or {},
    }


def run_files(args: argparse.Namespace, *, now: datetime) -> dict:
    """ファイルから判定し、HTML と同じ 3 つの CSV を書く。SQLite には書かない。"""
    if not args.stock_file or not args.orders_file:
        raise InputError("ファイル入力では、--stock-file と --orders-file の両方を指定してください。")
    today = _today(args, now)
    _check_params(args)
    stock_date = args.stock_date or today
    if stock_date > today:
        raise InputError("在庫取得日は今日以前の日付を指定してください。")

    stock = read_stock_file(args.stock_file)
    orders = read_orders_file(args.orders_file)
    dates = sorted(o["date"] for o in orders["rows"])
    min_date, max_date = dates[0], dates[-1]
    yesterday = date_shift(today, -1)
    end = args.end or (max_date if max_date < yesterday else yesterday)

    result = evaluate(
        stock,
        orders["rows"],
        end=end,
        days=args.days,
        target=args.target,
        share=args.share,
        stock_date=stock_date,
        history=[],
        min_date=min_date,
        max_date=max_date,
        today=today,
    )
    return {
        "result": result,
        "counts": _counts(result),
        "files": _write_csv(args, now, result),
        "stock_count": len(stock),
        "order_rows": len(orders["rows"]),
        "cancelled": orders["cancelled"],
    }


class Sources:
    """API で動くときの読み取り先。テストでは偽物に差し替える。"""

    def closed(self, day: str) -> str | None:
        from business_day import closed_reason, is_company_closed

        return closed_reason(date.fromisoformat(day), is_company_closed)

    def database(self):
        from alert_stock import connect
        from wholesale_stock import load_config

        return connect(load_config())

    def fetch_orders(self, start: str, end: str) -> dict:
        from amazon_sales import fetch_orders

        return fetch_orders(start, end)

    def notify(self, message: str) -> str:
        """Chatwork に送る。設定ファイルが無ければ送らない。返り値はログに出す一言。"""
        from notify_chatwork import load_config, post_chatwork

        path = config_path(CHATWORK_FILE)
        if not path.exists():
            return f"通知の設定（{CHATWORK_FILE}）が無いため、送っていません"
        post_chatwork(load_config(path), {"message": message})
        return "Chatwork に送りました"


def run_api(args: argparse.Namespace, *, now: datetime, sources: Sources | None = None) -> dict:
    """販売管理と Amazon から読んで判定し、SQLite に残す（--dry-run を除く）。

    どれかの取得に失敗したら例外で止まり、結果は作らない。在庫を 0 と見なして続けることはしない（T19）。
    """
    from alert_stock import read_backlog, read_stock

    sources = sources or Sources()
    today = _today(args, now)
    _check_params(args)
    if args.backfill is not None:
        _check_range("--backfill は1～90日の整数を入力してください。", args.backfill, 1, 90)
    if not args.force:
        reason = sources.closed(today)
        if reason:
            return {"skipped": reason}
    db = _db(args)
    end = date_shift(today, -1)
    start = date_shift(end, 1 - max(args.days, SHORT_DAYS))
    fetch_start = _fetch_start(db, start, end, args.backfill)
    fetched = sources.fetch_orders(fetch_start, end)
    stored = alert_store.load_sales(db, start, date_shift(fetch_start, -1)) if fetch_start > start else []
    orders = stored + fetched["rows"]
    if not orders:
        raise InputError("Amazon の注文が 1 件もありません。")

    with sources.database() as cursor:
        stock, issues = read_stock(cursor)
        result = evaluate(
            stock,
            orders,
            end=end,
            days=args.days,
            target=args.target,
            share=args.share,
            stock_date=today,
            history=alert_store.load_history(db, today),
            min_date=min(start, fetch_start),
            max_date=end,
            today=today,
        )
        backlog = read_backlog(cursor, stock, [g["code"] for g in result["all"]])
        cart = _cart(args, db, cursor, today, now)
    add_order_status(result, backlog, today)
    result["stockIssues"] = issues
    counts = {**_counts(result), **order_counts(result["alerts"])}
    report = {
        "result": result,
        "counts": counts,
        "files": _write_csv(args, now, result),
        "stock_count": len(stock),
        "fetched": fetched.get("counts", {}),
        "sales_start": fetch_start,
        "run_id": None,
        "cart": cart,
    }
    if not args.dry_run:
        stamp = now.isoformat(timespec="seconds")
        report["run_id"] = alert_store.save_run(
            db,
            started_at=stamp,
            finished_at=datetime.now(JST).isoformat(timespec="seconds"),
            today=today,
            params=_params(args),
            source="api",
            result=result,
            stock=stock,
            backlog=backlog,
            orders=fetched["rows"],
            sales_start=fetch_start,
            counts=counts,
            fetched_at=stamp,
        )
        payload = alert_publish.build_payload(
            result, params=_params(args), counts=counts, stock_count=len(stock), run_at=stamp,
            finished_at=datetime.now(JST).isoformat(timespec="seconds"),
        )
        payload["cart"] = cart
        payload["sales"] = _sales(db, result["end"])
        web_dir = _web_dir(args)
        alert_publish.publish_success(web_dir, payload, today)
        report["web_dir"] = web_dir
        report["notice"] = _notify(sources, alert_publish.success_message(payload, args.settings["url"]))
    return report


def cart_settings(raw: dict):
    """settings.json の CART_PROFIT_SETTINGS（min_rate、min_amount）。無ければ 5%・300 円。"""
    from decimal import Decimal

    from cart_profit import Settings

    defaults = Settings()
    return Settings(
        rate=Decimal(str(raw.get("min_rate", defaults.rate))),
        amount=Decimal(str(raw.get("min_amount", defaults.amount))),
    )


def _cart(args: argparse.Namespace, db: Path, cursor, today: str, now: datetime) -> dict:
    """カート喪失・利益判定。ここで失敗しても卸在庫の結果は出す（理由だけを返す）。"""
    try:
        import cart_judge

        return cart_judge.morning(db, cursor, today=today, now=now, settings=cart_settings(args.settings.get("cart") or {}),
                                  save=not args.dry_run)
    except Exception as exc:  # カートの失敗で卸在庫チェックを止めない（仕様 Task C6）
        message = f"{type(exc).__name__}: {exc}"[:300]
        print("カート喪失の判定ができませんでした: " + message, file=sys.stderr)
        return {"status": "error", "error": message}


def _sales(db: Path, end: str) -> dict:
    """7／14／30 日の販売比較（表示だけ）。ここで失敗しても卸在庫の結果は出す（Task C9）。"""
    try:
        import sales_summary

        return sales_summary.load(db, end)
    except Exception as exc:  # 表示用の集計の失敗で、保存した結果の配信を止めない
        message = f"{type(exc).__name__}: {exc}"[:300]
        print("販売の比較を作れませんでした: " + message, file=sys.stderr)
        return {"status": "error", "error": message}


def _notify(sources: Sources, message: str) -> str:
    """通知の失敗では、保存と配信をやり直さない。理由だけを返す。"""
    try:
        return sources.notify(message)
    except (SystemExit, OSError, ValueError) as exc:
        return "通知できませんでした: " + str(exc.code if isinstance(exc, SystemExit) else exc)


def _web_dir(args: argparse.Namespace) -> Path:
    return args.web_dir or args.settings["web_dir"]


def _fetch_start(db: Path, start: str, end: str, backfill: int | None) -> str:
    """Amazon から取る最初の日。直近 14 日は毎回取り直し、それより前に保存の無い日があればそこから取る。"""
    if backfill:
        return min(start, date_shift(end, 1 - backfill))
    recent = date_shift(end, 1 - REFETCH_DAYS)
    if recent <= start:
        return recent
    have = alert_store.sales_dates(db, start, date_shift(recent, -1))
    day = start
    while day < recent:
        if day not in have:
            return day
        day = date_shift(day, 1)
    return recent


def _db(args: argparse.Namespace) -> Path:
    return args.db or app_root() / "data" / "wholesale_alert.db"


def _params(args: argparse.Namespace) -> dict:
    return {"days": args.days, "target": args.target, "share": args.share, "urgent": URGENT_DAYS}


def _today(args: argparse.Namespace, now: datetime) -> str:
    return args.today or now.astimezone(JST).date().isoformat()


def _check_params(args: argparse.Namespace) -> None:
    _check_range("集計日数は1～90日の整数を入力してください。", args.days, 1, 90)
    _check_range("目標日数は5～90日の整数を入力してください。", args.target, 5, 90)
    _check_range("横浜の想定販売配分は1～99%を入力してください。", args.share, 1, 99)


def _check_range(message: str, value: int, low: int, high: int) -> None:
    if not low <= value <= high:
        raise InputError(message)


def _counts(result: dict) -> dict:
    return {
        "stockout": sum(1 for g in result["alerts"] if g["status"] == "欠品"),
        "urgent": sum(1 for g in result["alerts"] if g["status"] == "緊急"),
        "warehouse": sum(1 for g in result["alerts"] if g["status"] == "倉庫別緊急"),
        "alerts": len(result["alerts"]),
        "unmatched": len(result["unknown"]),
        "unknown_stock": len(result["invalid"]),
    }


def _write_csv(args: argparse.Namespace, now: datetime, result: dict) -> list[Path]:
    out = args.out or app_root() / "output" / "wholesale_alert" / now.strftime("%Y%m%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name, rows in (
        simple_rows(result, args.days, args.target),
        detail_rows(result, args.days, args.target),
        unknown_rows(result),
    ):
        path = out / name
        path.write_bytes(to_csv(rows).encode("utf-8"))
        written.append(path)
    return written


def main(argv=None, *, sources: Sources | None = None, now: datetime | None = None) -> int:
    args = parse_args(argv)
    now = now or datetime.now(JST)
    sources = sources or Sources()
    use_files = bool(args.stock_file or args.orders_file)
    try:
        report = run_files(args, now=now) if use_files else run_api(args, now=now, sources=sources)
    except (InputError, OSError, RuntimeError, SystemExit) as exc:
        message = str(exc.code if isinstance(exc, SystemExit) else exc)
        print("算出できませんでした: " + message, file=sys.stderr)
        if not use_files and not args.dry_run:
            try:
                alert_store.save_failure(
                    _db(args),
                    started_at=now.isoformat(timespec="seconds"),
                    finished_at=datetime.now(JST).isoformat(timespec="seconds"),
                    params=_params(args),
                    source="api",
                    error=message[:1000],
                )
            except Exception as store_exc:  # 失敗の記録に失敗しても、元の失敗を返す
                print("失敗の記録もできませんでした: " + type(store_exc).__name__, file=sys.stderr)
            try:
                status = alert_publish.publish_failure(
                    _web_dir(args), run_at=now.isoformat(timespec="seconds"),
                    finished_at=datetime.now(JST).isoformat(timespec="seconds"), error=message[:500],
                )
                print(_notify(sources, alert_publish.failure_message(message[:500], status.get("lastSuccess"), args.settings["url"])), file=sys.stderr)
            except Exception as publish_exc:
                print("失敗の配信もできませんでした: " + type(publish_exc).__name__, file=sys.stderr)
        return 1
    if "skipped" in report:
        print("休業日のため何もしません: " + report["skipped"])
        return 0
    result, counts = report["result"], report["counts"]
    print(f"規則の版 {RULE_VERSION} ／ 集計 {result['start']}～{result['end']}（{args.days}日） ／ 在庫取得 {result['stockDate']}")
    if use_files:
        print(
            f"定番 {report['stock_count']:,}商品・照合 {len(result['all'])}商品・注文 {result['rows']}明細"
            f"（注文全体 {report['order_rows']}明細、明示キャンセル除外 {report['cancelled']}明細）"
        )
    else:
        print(
            f"定番 {report['stock_count']:,}商品・照合 {len(result['all'])}商品・注文 {result['rows']}明細"
            f"（Amazon から {report['sales_start']} 以降を取得: {report['fetched']}）"
        )
    print(
        f"欠品 {counts['stockout']}／緊急 {counts['urgent']}／倉庫別のみ緊急 {counts['warehouse']}"
        f"／抽出 {counts['alerts']}／未照合SKU {counts['unmatched']}／在庫要確認 {counts['unknown_stock']}"
    )
    if "order_needed" in counts:
        print(
            f"要発注・追加発注 {counts['order_needed']}／納期超過 {counts['overdue']}／入荷待ち {counts['awaiting']}"
            f"／要確認 {counts['check']}／在庫内 {counts['within']}"
        )
        if report.get("cart"):
            import cart_judge

            print(cart_judge.message(report["cart"]))
        if report["run_id"] is None:
            print("SQLite・配信・通知はしていません（--dry-run）")
        else:
            print(f"SQLite に保存しました（実行ID {report['run_id']}）／配信 {report['web_dir']}／{report['notice']}")
    for path in report["files"]:
        print(path)
    return 0


class _Tee:
    """画面とログファイルの両方に書く。"""

    def __init__(self, stream, handle) -> None:
        self.stream, self.handle = stream, handle

    def write(self, text: str) -> int:
        self.stream.write(text)
        self.handle.write(text)
        return len(text)

    def flush(self) -> None:
        self.stream.flush()
        self.handle.flush()


@contextlib.contextmanager
def _logging(folder: Path, now: datetime, name: str = "wholesale_alert"):
    """画面への出力を、日ごとのログファイル（output/<name>/logs）にも残す。ログに書けなくても実行は止めない。"""
    path = folder / f"{name}_{now:%Y%m%d}.log"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        bom = "" if path.exists() else "\ufeff"  # メモ帳で文字化けしないよう、新しいファイルにだけ付ける
        handle = path.open("a", encoding="utf-8")
        handle.write(bom)
    except OSError:
        yield
        return
    with handle, contextlib.redirect_stdout(_Tee(sys.stdout, handle)), contextlib.redirect_stderr(_Tee(sys.stderr, handle)):
        print(f"=== 開始 {now.isoformat(timespec='seconds')} 引数: {' '.join(sys.argv[1:]) or 'なし'}")
        try:
            yield
        finally:
            print(f"=== 終了 {datetime.now(JST).isoformat(timespec='seconds')}")


def cli() -> int:
    now = datetime.now(JST)
    with _logging(app_root() / "output" / "wholesale_alert" / "logs", now):
        return main(now=now)


if __name__ == "__main__":
    raise SystemExit(cli())
