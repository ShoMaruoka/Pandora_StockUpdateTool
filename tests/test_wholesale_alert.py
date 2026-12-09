"""卸在庫チェックの入口（ファイル入力）。小さな CSV で、判定から CSV 出力まで通ることを確かめる。"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from alert_export import to_csv  # noqa: E402
from alert_files import JST, InputError  # noqa: E402
from wholesale_alert import main, parse_args, run_files  # noqa: E402

STOCK = (
    "商品CD,WebCD,商品名,規格,仕入先CD,仕入先名,在庫横浜,在庫八尾,在庫八尾2,在庫西\n"
    "4900000000001,100001,欠品の商品,,1,仕入先,0,0,,\n"
    "4900000000002,100002,緊急の商品,,1,仕入先,4,5,,\n"
    "4900000000003,100003,横浜だけ無い商品,,1,仕入先,0,25,,\n"
    "4900000000004,100004,足りている商品,,1,仕入先,50,50,,\n"
    "4900000000005,100005,在庫不明の商品,,1,仕入先,,5,,\n"
)
HEAD = "order-id\torder-item-id\tpurchase-date\tsku\tproduct-name\tquantity-purchased\tshipment-status\n"
NOW = datetime(2026, 12, 9, 7, 30, tzinfo=JST)


def orders_text() -> str:
    lines = [HEAD]
    n = 0
    for sku in ("100001", "100002", "100003", "100004", "100005", "100002x2", "999999"):
        for day in range(2, 9):
            n += 1
            lines.append(f"503-{n}\t{n}\t2026-12-0{day}T03:00:00+00:00\t{sku}\t商品\t1\t\n")
    return "".join(lines)


class WholesaleAlertFilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "stock.csv").write_text(STOCK, encoding="cp932")
        (self.dir / "orders.txt").write_text(orders_text(), encoding="cp932")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def args(self, *extra: str):
        return parse_args(
            ["--stock-file", str(self.dir / "stock.csv"), "--orders-file", str(self.dir / "orders.txt"), "--out", str(self.dir / "out"), *extra]
        )

    def test_counts_and_three_csv_files(self) -> None:
        report = run_files(self.args(), now=NOW)
        result = report["result"]
        self.assertEqual((result["start"], result["end"], result["stockDate"]), ("2026-12-02", "2026-12-08", "2026-12-09"))
        self.assertEqual(
            report["counts"],
            {"stockout": 1, "urgent": 1, "warehouse": 1, "alerts": 3, "unmatched": 1, "unknown_stock": 1},
        )
        self.assertEqual(
            sorted(p.name for p in report["files"]),
            sorted(["卸在庫_発注用_20261209.csv", "卸在庫_緊急発注_20261208.csv", "卸在庫_照合要確認_20261208.csv"]),
        )
        simple = (self.dir / "out" / "卸在庫_発注用_20261209.csv").read_bytes()
        self.assertTrue(simple.startswith("﻿".encode("utf-8")))
        self.assertIn('"欠品","100001"'.encode("utf-8"), simple)
        unknown = (self.dir / "out" / "卸在庫_照合要確認_20261208.csv").read_text(encoding="utf-8-sig")
        self.assertIn('"999999"', unknown)
        self.assertIn("対象卸在庫の数値が空欄または不正", unknown)

    def test_set_sku_counts_in_units(self) -> None:
        result = run_files(self.args(), now=NOW)["result"]
        urgent = next(g for g in result["all"] if g["code"] == "100002")
        self.assertEqual((urgent["ordered"], urgent["units"]), (14, 21))

    def test_end_defaults_to_yesterday(self) -> None:
        later = datetime(2026, 12, 10, 7, 30, tzinfo=JST)
        result = run_files(self.args(), now=later)["result"]
        self.assertEqual(result["end"], "2026-12-08")  # 注文の最終日が昨日より前なら、その日

    def test_bad_parameters_and_missing_files(self) -> None:
        for extra in (["--days", "0"], ["--target", "4"], ["--share", "100"], ["--stock-date", "2026-12-10"]):
            with self.assertRaises(InputError, msg=extra):
                run_files(self.args(*extra), now=NOW)
        with self.assertRaises(InputError):
            run_files(parse_args(["--stock-file", str(self.dir / "stock.csv")]), now=NOW)

    def test_main_reports_error_without_traceback(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main(["--stock-file", str(self.dir / "orders.txt"), "--orders-file", str(self.dir / "orders.txt"), "--out", str(self.dir / "out")])
        self.assertEqual(code, 1)
        self.assertIn("算出できませんでした", stderr.getvalue())
        self.assertIn("A～J列が想定と異なります", stderr.getvalue())

    def test_formula_like_text_is_escaped(self) -> None:
        text = to_csv([["=SUM(A1)", "-1", -1, None, 4.5, 3.0]])
        self.assertEqual(text, '﻿"\'=SUM(A1)","\'-1","-1","","4.5","3"')


if __name__ == "__main__":
    unittest.main()
