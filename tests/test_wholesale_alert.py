"""卸在庫チェックの入口（ファイル入力）。小さな CSV で、判定から CSV 出力まで通ることを確かめる。"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from alert_export import to_csv  # noqa: E402
from alert_files import JST, InputError, japan_date  # noqa: E402
from wholesale_alert import load_settings, main, parse_args, run_api, run_files  # noqa: E402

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



class FakeSources:
    """販売管理と Amazon の代わり。STOCK と同じ在庫、orders_text と同じ注文を返す。"""

    def __init__(self, *, closed=None, fail=None):
        self.closed_reason, self.fail, self.fetched, self.sent = closed, fail, [], []

    def notify(self, message):
        self.sent.append(message)
        return "送りました"

    def closed(self, day):
        return self.closed_reason

    def fetch_orders(self, start, end):
        self.fetched.append((start, end))
        if self.fail:
            raise SystemExit(self.fail)
        rows = []
        for n, line in enumerate(orders_text().splitlines()[1:]):
            cells = line.split("\t")
            day = japan_date(cells[2])
            if start <= day <= end:
                rows.append({"sku": cells[3], "name": cells[4], "date": day, "q": int(cells[5])})
        return {"rows": rows, "counts": {"lines": len(rows)}}

    @contextlib.contextmanager
    def database(self):
        view = []
        for line in STOCK.splitlines()[1:]:
            c = line.split(",")
            view.append((c[0], c[1], c[2], c[3], c[4], c[5], *[int(x) if x else None for x in c[6:10]]))
        yield FakeCursor([view, [("4900000000002", 120, 10)], [("4900000000002", 120, datetime(2026, 12, 11))]])


class FakeCursor:
    def __init__(self, answers):
        self.answers = list(answers)

    def execute(self, sql, params=None):
        pass

    def fetchall(self):
        return self.answers.pop(0) if self.answers else []


class WholesaleAlertApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "alert.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_api(self, *extra, sources=None):
        sources = sources or FakeSources()
        args = parse_args(["--db", str(self.db), "--out", str(self.dir / "out"), "--web-dir", str(self.dir / "web"), *extra])
        return run_api(args, now=NOW, sources=sources), sources

    def test_closed_day_does_nothing(self) -> None:
        report, sources = self.run_api(sources=FakeSources(closed="土曜日"))
        self.assertEqual(report, {"skipped": "土曜日"})
        self.assertEqual(sources.fetched, [])
        forced, sources = self.run_api("--force", "--dry-run", sources=FakeSources(closed="土曜日"))
        self.assertIn("result", forced)

    def test_dry_run_writes_no_database(self) -> None:
        report, sources = self.run_api("--dry-run")
        self.assertFalse(self.db.exists())
        self.assertFalse((self.dir / "web").exists())
        self.assertEqual(sources.sent, [])
        self.assertIsNone(report["run_id"])
        self.assertEqual(sources.fetched, [("2026-11-25", "2026-12-08")])  # 直近 14 日を取り直す
        self.assertEqual(report["counts"]["alerts"], 3)
        urgent = next(g for g in report["result"]["alerts"] if g["code"] == "100002")
        self.assertEqual((urgent["orderStatus"], urgent["backlog"], urgent["shortAfter"], urgent["dueDate"]), ("追加発注", 10, 2, "2026-12-11"))  # 目標 21 個に在庫 9＋発注残 10

    def test_saved_run_and_stored_sales(self) -> None:
        report, sources = self.run_api()
        self.assertEqual(report["run_id"], 1)
        latest = json.loads((self.dir / "web" / "data" / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual((latest["stockDate"], latest["counts"]["alerts"], len(latest["alerts"])), ("2026-12-09", 3, 3))
        self.assertTrue((self.dir / "web" / "data" / "results" / "2026-12-09.json").exists())
        sales = latest["sales"]  # 7／14／30 日の比較（Task C9）。取ったのは 14 日分なので 30 日は期間不足
        self.assertEqual((sales["end"], [w["complete"] for w in sales["windows"]]), ("2026-12-08", [True, True, False]))
        self.assertTrue(sales["items"] and all(i["qty"][2] is None for i in sales["items"]))
        self.assertEqual(len(sources.sent), 1)
        self.assertTrue(sources.sent[0].startswith("卸在庫チェック 12/9: 要発注・追加発注 "))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT status, source FROM run").fetchall(), [("成功", "api")])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_snapshot").fetchone(), (5,))
        # 30 日で集計するときは、保存の無い日から取る
        _, sources = self.run_api("--days", "30", "--dry-run")
        self.assertEqual(sources.fetched, [("2026-11-09", "2026-12-08")])

    def test_backfill_ninety_days(self) -> None:
        _, sources = self.run_api("--backfill", "90", "--dry-run")
        self.assertEqual(sources.fetched, [("2026-09-10", "2026-12-08")])
        with self.assertRaises(InputError):
            self.run_api("--backfill", "91", "--dry-run")

    def test_fetch_failure_makes_no_result(self) -> None:  # T19
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            sources = FakeSources(fail="Amazon がエラーを返しました (403)")
            code = main(["--db", str(self.db), "--out", str(self.dir / "out"), "--web-dir", str(self.dir / "web")], sources=sources, now=NOW)
        self.assertEqual(code, 1)
        self.assertIn("403", stderr.getvalue())
        self.assertFalse((self.dir / "out").exists())
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT status, error FROM run").fetchall(), [("失敗", "Amazon がエラーを返しました (403)")])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_snapshot").fetchone(), (0,))
        status = json.loads((self.dir / "web" / "data" / "status.json").read_text(encoding="utf-8"))
        self.assertEqual((status["state"], status["lastSuccess"]), ("失敗", None))
        self.assertFalse((self.dir / "web" / "data" / "latest.json").exists())
        self.assertIn("理由: Amazon がエラーを返しました (403)", sources.sent[0])

    def test_notify_failure_does_not_fail_run(self) -> None:
        sources = FakeSources()

        def broken(message):
            raise SystemExit("Chatwork へ接続できません")

        sources.notify = broken
        report, _ = self.run_api(sources=sources)
        self.assertEqual(report["notice"], "通知できませんでした: Chatwork へ接続できません")
        self.assertTrue((self.dir / "web" / "data" / "latest.json").exists())

    def test_cart_is_added_without_watch(self) -> None:
        # 夜の観測がまだ無い: 卸在庫の結果はそのまま、カートは「更新できませんでした」
        report, sources = self.run_api()
        self.assertEqual(report["counts"]["alerts"], 3)
        latest = json.loads((self.dir / "web" / "data" / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual((latest["cart"]["status"], latest["cart"]["rows"]), ("stale", []))
        self.assertEqual(latest["cart"]["settings"], {"rate": 5, "amount": 300})
        self.assertIn("\nカート喪失 未対応 0（新規 0／継続 0）", sources.sent[0])
        self.assertIn("更新できませんでした", sources.sent[0])

    def test_cart_failure_does_not_stop_wholesale(self) -> None:
        import cart_judge

        original = cart_judge.morning
        cart_judge.morning = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("壊れた"))
        try:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                report, sources = self.run_api()
        finally:
            cart_judge.morning = original
        self.assertEqual(report["run_id"], 1)
        self.assertEqual(report["cart"], {"status": "error", "error": "RuntimeError: 壊れた"})
        self.assertIn("カート喪失: 判定できませんでした（RuntimeError: 壊れた）", sources.sent[0])
        self.assertIn("壊れた", stderr.getvalue())

    def test_cart_settings(self) -> None:
        from decimal import Decimal

        from wholesale_alert import cart_settings

        self.assertEqual(cart_settings({}).rate, Decimal(5))
        settings = cart_settings({"min_rate": 7.5, "min_amount": 500})
        self.assertEqual((settings.rate, settings.amount), (Decimal("7.5"), Decimal(500)))
        with self.assertRaises(ValueError):
            cart_settings({"min_rate": 100})

    def test_settings_params_are_defaults(self) -> None:
        path = self.dir / "settings.json"
        data = {"WHOLESALE_ALERT_WEB_DIR": "D:/web", "WHOLESALE_ALERT_URL": "http://srv:8081/",
                "WHOLESALE_ALERT_PARAMS": {"days": 14, "target_days": 10, "yokohama_percent": 40}}
        path.write_text(json.dumps(data), encoding="utf-8")
        settings = load_settings(path)
        self.assertEqual((settings["params"], settings["url"], settings["web_dir"]), ({"days": 14, "target": 10, "share": 40}, "http://srv:8081/", Path("D:/web")))
        self.assertEqual(load_settings(self.dir / "none.json")["params"], {"days": 7, "target": 7, "share": 50})

    def test_api_and_files_agree(self) -> None:  # T22
        (self.dir / "stock.csv").write_text(STOCK, encoding="cp932")
        (self.dir / "orders.txt").write_text(orders_text(), encoding="cp932")
        files = run_files(parse_args(["--stock-file", str(self.dir / "stock.csv"), "--orders-file", str(self.dir / "orders.txt"), "--out", str(self.dir / "f")]), now=NOW)
        api, _ = self.run_api("--dry-run")
        pick = lambda r: [(g["code"], g["status"], g["units"], g["needed"], g["cap"], g["short"]) for g in r["result"]["alerts"]]
        self.assertEqual(pick(files), pick(api))
        self.assertEqual(files["counts"], {k: api["counts"][k] for k in files["counts"]})


class LoggingTest(unittest.TestCase):
    def test_output_is_also_written_to_daily_log(self) -> None:
        from wholesale_alert import _logging

        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()) as screen:
            folder = Path(tmp) / "logs"
            with _logging(folder, NOW):
                print("欠品 3")
                print("算出できませんでした: x", file=sys.stderr)
            text = (folder / "wholesale_alert_20261209.log").read_text(encoding="utf-8-sig")
        self.assertIn("=== 開始 2026-12-09T07:30:00+09:00", text)
        self.assertIn("欠品 3", text)
        self.assertIn("算出できませんでした: x", text)
        self.assertIn("欠品 3", screen.getvalue())

if __name__ == "__main__":
    unittest.main()
