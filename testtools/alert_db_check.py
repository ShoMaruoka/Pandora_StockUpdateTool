"""卸在庫チェックの販売管理の読み取りを、開発 PC から 1 回試す。SELECT だけ。件数などの集計だけを表示する。

定番在庫ファイル（「在庫数の出力」で作った .xls か CSV）を渡すと、ビューの値と突き合わせる。
注文レポートを渡すと、その販売がある商品の発注残も読む。

py -3 testtools/alert_db_check.py [--stock-file 定番在庫.xls] [--orders-file 注文.txt]
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from alert_files import read_orders_file, read_stock_file  # noqa: E402
from alert_rules import calculate  # noqa: E402
from alert_stock import connect, read_backlog, read_stock  # noqa: E402
from wholesale_stock import load_config  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stock-file", type=Path)
    parser.add_argument("--orders-file", type=Path)
    parser.add_argument("--end", default="2026-12-08")
    args = parser.parse_args()

    started = time.monotonic()
    with connect(load_config()) as cursor:
        stock, issues = read_stock(cursor)
        print(f"ビュー（定番在庫=1）: WebCD {len(stock):,} 件（{time.monotonic() - started:.1f} 秒）")
        print(f"  WebCD が複数の商品CD: {len(issues):,} 件")
        for key, label in (("g", "横浜"), ("h", "八尾"), ("i", "八尾2"), ("j", "西")):
            print(f"  {label} 不明（NULL・負数）: {sum(1 for g in stock.values() if g[key] is None):,} 件")
        print(f"  在庫合計が不明: {sum(1 for g in stock.values() if g['stock'] is None):,} 件、0: {sum(1 for g in stock.values() if g['stock'] == 0):,} 件")
        print(f"  特殊商品: {sum(1 for g in stock.values() if g['special']):,} 件")

        if args.stock_file:
            file_stock = read_stock_file(args.stock_file)
            codes = set(file_stock)
            print(f"ファイル: WebCD {len(codes):,} 件")
            print(f"  ビューにある: {len(codes & set(stock)):,} 件、無い: {len(codes - set(stock)):,} 件")
            print(f"  ビューだけ: {len(set(stock) - codes):,} 件")
            same = Counter()
            for code in codes & set(stock):
                a, b = file_stock[code], stock[code]
                same["一致" if (a["g"], a["h"], a["i"], a["j"]) == (b["g"], b["h"], b["i"], b["j"]) else "違う"] += 1
                if a["jan"] != b["jan"]:
                    same["商品CDが違う"] += 1
            print(f"  倉庫の値: {dict(same)}（ファイルを作った時刻との差で、違うものがあってよい）")
            zeros = [c for c in stock if c.isdigit() and c.startswith("0")]
            print(f"  ビューの WebCD で先頭が 0: {len(zeros):,} 件（うちファイルに無い {len(set(zeros) - codes):,} 件）")

        if args.orders_file:
            orders = read_orders_file(args.orders_file)["rows"]
            result = calculate(stock, orders, args.end, 7, 5, 7)
            sold = [g["code"] for g in result["all"]]
            backlog = read_backlog(cursor, stock, sold)
            with_qty = {c: e for c, e in backlog.items() if any((v or 0) > 0 for v in e["qty"].values())}
            unknown = [c for c, e in backlog.items() if any(v is None for v in e["qty"].values())]
            print(f"販売のある商品 {len(sold)} 件（未照合 SKU {len(result['unknown'])} 件）")
            print(f"  T810在庫 に行がある: {len(backlog)} 件、発注残あり: {len(with_qty)} 件、発注残が不明: {len(unknown)} 件")
            print(f"  希望納期がある: {sum(1 for e in backlog.values() if e['due'])} 件")
    print(f"合計 {time.monotonic() - started:.1f} 秒")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
