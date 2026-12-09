"""卸在庫・緊急発注チェックの入口。

今はファイル入力（--stock-file と --orders-file）だけで動く。販売管理ビューと Amazon の API からの取得、
SQLite への保存、配信、通知は、実装計画の Task 4 以降で足す。
仕様: docs/卸在庫チェック_仕様.md

例:
  py -3 tools/wholesale_alert.py --stock-file 定番在庫.xls --orders-file 注文.txt --end 2026-12-08 --dry-run
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from alert_export import detail_rows, simple_rows, to_csv, unknown_rows
from alert_files import JST, InputError, read_orders_file, read_stock_file
from alert_rules import RULE_VERSION, date_shift, evaluate
from secrets_dir import app_root


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="卸在庫・緊急発注チェック")
    parser.add_argument("--stock-file", type=Path, help="定番在庫（.xls、または A〜J 列の CSV／TSV）")
    parser.add_argument("--orders-file", type=Path, help="Amazon の注文レポート（.txt／.csv）")
    parser.add_argument("--end", help="集計終了日 YYYY-MM-DD。省略時は注文の最終日と昨日の早い方")
    parser.add_argument("--stock-date", help="在庫取得日 YYYY-MM-DD。省略時は今日")
    parser.add_argument("--days", type=int, default=7, help="集計日数 1〜90")
    parser.add_argument("--target", type=int, default=7, help="確保目標日数 5〜90")
    parser.add_argument("--share", type=int, default=50, help="横浜の想定販売配分（%%）1〜99")
    parser.add_argument("--out", type=Path, help="CSV の出力先。省略時は output/wholesale_alert/<日時>")
    parser.add_argument("--dry-run", action="store_true", help="保存・配信・通知をしない（今は常にこの動き）")
    parser.add_argument("--today", help=argparse.SUPPRESS)  # テスト用。今日の日付を固定する
    return parser.parse_args(argv)


def run_files(args: argparse.Namespace, *, now: datetime) -> dict:
    """ファイルから判定し、HTML と同じ 3 つの CSV を書く。"""
    if not args.stock_file or not args.orders_file:
        raise InputError("今はファイル入力だけに対応しています。--stock-file と --orders-file を指定してください。")
    today = args.today or now.astimezone(JST).date().isoformat()
    _check_range("集計日数は1～90日の整数を入力してください。", args.days, 1, 90)
    _check_range("目標日数は5～90日の整数を入力してください。", args.target, 5, 90)
    _check_range("横浜の想定販売配分は1～99%を入力してください。", args.share, 1, 99)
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
    counts = {
        "stockout": sum(1 for g in result["alerts"] if g["status"] == "欠品"),
        "urgent": sum(1 for g in result["alerts"] if g["status"] == "緊急"),
        "warehouse": sum(1 for g in result["alerts"] if g["status"] == "倉庫別緊急"),
        "alerts": len(result["alerts"]),
        "unmatched": len(result["unknown"]),
        "unknown_stock": len(result["invalid"]),
    }
    return {
        "result": result,
        "counts": counts,
        "files": written,
        "stock_count": len(stock),
        "order_rows": len(orders["rows"]),
        "cancelled": orders["cancelled"],
    }


def _check_range(message: str, value: int, low: int, high: int) -> None:
    if not low <= value <= high:
        raise InputError(message)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        report = run_files(args, now=datetime.now(JST))
    except (InputError, OSError) as exc:
        print("算出できませんでした: " + str(exc), file=sys.stderr)
        return 1
    result, counts = report["result"], report["counts"]
    print(f"規則の版 {RULE_VERSION} ／ 集計 {result['start']}～{result['end']}（{args.days}日） ／ 在庫取得 {result['stockDate']}")
    print(
        f"定番 {report['stock_count']:,}商品・照合 {len(result['all'])}商品・注文 {result['rows']}明細"
        f"（注文全体 {report['order_rows']}明細、明示キャンセル除外 {report['cancelled']}明細）"
    )
    print(
        f"欠品 {counts['stockout']}／緊急 {counts['urgent']}／倉庫別のみ緊急 {counts['warehouse']}"
        f"／抽出 {counts['alerts']}／未照合SKU {counts['unmatched']}／在庫要確認 {counts['unknown_stock']}"
    )
    for path in report["files"]:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
