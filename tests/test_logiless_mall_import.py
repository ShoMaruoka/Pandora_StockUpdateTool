"""注残取込（logiless_mall）の 1 回分の流れと通知。API・DB へは接続しない。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from logiless_mall_import import (  # noqa: E402
    RunResult,
    base_orders_since,
    CHATWORK_FILE,
    build_import_report,
    build_notices,
    chatwork_config,
    check_console_config,
    check_placed,
    console_importer,
    console_workdir,
    fetch_range,
    holding_reports,
    load_settings,
    mask_secrets,
    parse_since,
    parse_sp_results,
    prune_archive,
    resolve_import,
    route_report,
    run,
    waiting_files,
)
from logiless_tw230 import DONE, EXISTS, PENDING  # noqa: E402
from test_logiless_order_csv import sample_order  # noqa: E402

NOW = datetime(2026, 12, 3, 12, 15, 0)


class FetchRangeTest(unittest.TestCase):
    def test_continues_from_last_until_plus_one_second_to_one_minute_ago(self) -> None:
        since, until = fetch_range({"last_until": "2026-12-03 11:59:00"}, NOW, None)
        self.assertEqual(since, datetime(2026, 12, 3, 11, 59, 1))
        self.assertEqual(until, datetime(2026, 12, 3, 12, 14, 0))

    def test_first_run_needs_since(self) -> None:
        with self.assertRaises(SystemExit):
            fetch_range({}, NOW, None)
        self.assertEqual(fetch_range({}, NOW, datetime(2026, 12, 3, 8, 0))[0], datetime(2026, 12, 3, 8, 0))

    def test_since_argument_wins(self) -> None:
        since, _ = fetch_range({"last_until": "2026-12-03 11:59:00"}, NOW, datetime(2026, 12, 3, 9, 0))
        self.assertEqual(since, datetime(2026, 12, 3, 9, 0))

    def test_since_after_until_fails(self) -> None:
        with self.assertRaises(SystemExit):
            fetch_range({}, NOW, NOW)

    def test_parse_since(self) -> None:
        self.assertEqual(parse_since(["--since", "2026-12-03 08:00"]), datetime(2026, 12, 3, 8, 0))
        self.assertEqual(parse_since(["--since", "2026-12-03 08:00:30"]), datetime(2026, 12, 3, 8, 0, 30))
        self.assertIsNone(parse_since(["--dry-run"]))
        with self.assertRaises(SystemExit):
            parse_since(["--since", "12/03"])


class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / "in"
        self.folder.mkdir()
        self.archive = Path(self.tmp.name) / "archive"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def go(self, orders, states, state=None, now=NOW, import_csv="ok"):
        calls = {"imported": []}

        def fetch(since, until):
            calls["range"] = (since, until)
            return orders

        def read(codes):
            calls["codes"] = codes
            return states

        def imported(path):
            calls["imported"].append(path.read_bytes().decode("cp932"))
            if import_csv == "fail":
                raise SystemExit("CsvBatchProcessor が失敗しました")

        state = {} if state is None else state
        since, until = fetch_range(state, now, None if state.get("last_until") else datetime(2026, 12, 3, 12, 0))
        result = run(
            now=now, since=since, until=until, input_dir=self.folder, fetch_orders=fetch, read_states=read, state=state,
            import_csv=None if import_csv is None else imported, archive_dir=self.archive,
        )
        return result, state, calls

    def test_writes_only_orders_not_in_base_system_and_advances(self) -> None:
        orders = [sample_order(code="new-1"), sample_order(code="done-1"), sample_order(code="manual-1"), sample_order(code="pending-1")]
        result, state, calls = self.go(orders, {"done-1": DONE, "manual-1": EXISTS, "pending-1": PENDING})
        self.assertEqual(calls["range"], (datetime(2026, 12, 3, 12, 0), datetime(2026, 12, 3, 12, 14)))
        self.assertEqual((result.fetched, result.new, result.exists), (4, 1, 3))
        self.assertEqual(len(calls["imported"]), 1)
        text = calls["imported"][0]
        self.assertIn("new-1", text)
        self.assertEqual(result.csv_path.parent, self.archive / "done")  # 取り込んだら取込フォルダから外す
        self.assertEqual(list(self.folder.iterdir()), [])
        for code in ("done-1", "manual-1", "pending-1"):  # 日中に手で作った受注（EXISTS）も流さない
            self.assertNotIn(code, text)
        self.assertEqual(state["last_until"], "2026-12-03 12:14:00")
        self.assertEqual(sorted(state["placed"]), ["new-1", "pending-1"])  # 行だけある受注も、受注になるまで見張る

    def test_no_new_orders_writes_nothing_but_advances(self) -> None:
        result, state, calls = self.go([sample_order(code="done-1")], {"done-1": DONE})
        self.assertIsNone(result.csv_path)
        self.assertEqual(calls["imported"], [])
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(state["last_until"], "2026-12-03 12:14:00")

    def test_leftover_csv_from_an_interrupted_run_is_set_aside_not_imported(self) -> None:
        # 再起動などで前の回が途中で止まった。その回は位置を進めていないので、今回が同じ範囲を取り直す
        (self.folder / "SalesOrderLine-20261203120000.csv").write_bytes(b"x")
        state = {"last_until": "2026-12-03 11:59:00"}
        result, state, calls = self.go([sample_order(code="new-1"), sample_order(code="half-1")], {"half-1": PENDING}, state=state)
        self.assertEqual(result.interrupted, ["SalesOrderLine-20261203120000.csv"])
        self.assertTrue((self.archive / "interrupted" / "SalesOrderLine-20261203120000.csv").exists())
        self.assertEqual(len(calls["imported"]), 1)
        self.assertIn("new-1", calls["imported"][0])
        self.assertNotIn("half-1", calls["imported"][0])  # 行が入った受注はもう一度入れない（行が二重になる）

    def test_failed_import_moves_csv_aside_and_does_not_advance(self) -> None:
        state = {"last_until": "2026-12-03 11:59:00"}
        with self.assertRaises(SystemExit):
            self.go([sample_order(code="new-1")], {}, state=state, import_csv="fail")
        self.assertEqual(state["last_until"], "2026-12-03 11:59:00")
        self.assertNotIn("new-1", state.get("placed", {}))  # 次の回が取り直す
        self.assertEqual(len(list((self.archive / "failed").iterdir())), 1)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_dry_run_only_places(self) -> None:
        (self.folder / "SalesOrderLine-old.csv").write_bytes(b"x")
        result, _, _ = self.go([sample_order(code="new-1")], {}, import_csv=None)
        self.assertEqual(result.csv_path.parent, self.folder)
        self.assertEqual(result.interrupted, [])

    def test_temp_and_backup_files_do_not_block(self) -> None:
        (self.folder / "temp_SalesOrderLine-1.csv").write_bytes(b"x")
        (self.folder / "backup_SalesOrderLine-1.csv").write_bytes(b"x")
        self.assertEqual(waiting_files(self.folder), [])

    def test_placed_orders_are_checked_on_later_runs(self) -> None:
        _, state, _ = self.go([sample_order(code="new-1")], {})
        later = NOW + timedelta(minutes=15)
        _, state, calls = self.go([], {}, state=state, now=later)
        self.assertEqual(calls["codes"], ["new-1"])  # 今回の範囲に無くても、置いた受注は基幹を見にいく
        self.assertIn("new-1", state["placed"])
        _, state, _ = self.go([], {"new-1": DONE}, state=state, now=later + timedelta(minutes=15))
        self.assertEqual(state["placed"], {})

    def test_skipped_order_is_reported(self) -> None:
        result, _, _ = self.go([sample_order(code="odd-1", delivery_method="japanpost"), sample_order(code="new-1")], {})
        self.assertEqual(len(result.skipped), 1)
        self.assertIn("odd-1", result.skipped[0])


class PlacedTest(unittest.TestCase):
    def placed(self, at: datetime, notified=False) -> dict:
        return {"placed": {"a": {"placed_at": at.strftime("%Y-%m-%d %H:%M:%S"), "notified": notified}}}

    def test_reports_once_after_two_hours(self) -> None:
        state = self.placed(NOW)
        self.assertEqual(check_placed(state, {}, NOW + timedelta(hours=1, minutes=59)), [])
        self.assertEqual(check_placed(state, {}, NOW + timedelta(hours=2)), ["a"])
        self.assertEqual(check_placed(state, {}, NOW + timedelta(hours=3)), [])

    def test_pending_rows_are_not_enough(self) -> None:
        # SO9610 が作れなかった注文は行が消されるので、行があるだけ（未処理）では忘れない
        state = self.placed(NOW)
        check_placed(state, {"a": PENDING}, NOW + timedelta(minutes=15))
        self.assertIn("a", state["placed"])
        check_placed(state, {"a": EXISTS}, NOW + timedelta(minutes=30))
        self.assertEqual(state["placed"], {})

    def test_forgets_a_week_after_notice(self) -> None:
        state = self.placed(NOW - timedelta(days=7), notified=True)
        check_placed(state, {}, NOW)
        self.assertEqual(state["placed"], {})

    def test_base_orders_since_covers_oldest_placed(self) -> None:
        state = self.placed(datetime(2026, 12, 1, 9, 0))
        self.assertEqual(base_orders_since(state, datetime(2026, 12, 3, 12, 0)), datetime(2026, 11, 30))
        self.assertEqual(base_orders_since({}, datetime(2026, 12, 3, 12, 0)), datetime(2026, 12, 2))


class NoticeTest(unittest.TestCase):
    def failed(self, reason="トークンの更新に失敗しました"):
        return RunResult(status="failed", reason=reason)

    def test_same_failure_is_not_repeated_every_run(self) -> None:
        state: dict = {}
        self.assertEqual(len(build_notices(self.failed(), state, NOW)), 1)
        self.assertEqual(build_notices(self.failed(), state, NOW + timedelta(minutes=15)), [])
        self.assertEqual(len(build_notices(self.failed(), state, NOW + timedelta(hours=3))), 1)
        self.assertEqual(len(build_notices(self.failed("別の理由"), state, NOW + timedelta(hours=3, minutes=15))), 1)
        recovered = build_notices(RunResult(), state, NOW + timedelta(hours=4))
        self.assertEqual(len(recovered), 1)
        self.assertIn("復旧", recovered[0])
        self.assertNotIn("error", state)

    def test_skipped_and_missing_are_reported(self) -> None:
        notices = build_notices(RunResult(skipped=["x: 配送方法"], missing=["y"]), {}, NOW)
        self.assertEqual(len(notices), 2)
        self.assertIn("手で受注を作って", notices[0])

    def test_quiet_when_nothing_happens(self) -> None:
        self.assertEqual(build_notices(RunResult(), {}, NOW), [])


class SettingsTest(unittest.TestCase):
    def test_reads_three_keys(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            self.assertEqual(load_settings(path), {"input_dir": "", "console_exe": "", "console_config": ""})
            path.write_text(
                '{"LOGILESS_MALL_INPUT_DIR": "D:/in", "LOGILESS_MALL_CONSOLE_EXE": "D:/c/x.exe", "LOGILESS_MALL_CONSOLE_CONFIG": "D:/c/m.json"}',
                encoding="utf-8",
            )
            self.assertEqual(load_settings(path), {"input_dir": "D:/in", "console_exe": "D:/c/x.exe", "console_config": "D:/c/m.json"})

    def test_resolve_import_requires_everything(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / "in").mkdir()
            (base / "x.exe").write_bytes(b"")
            make_console_config_folder(base)
            config = write_config(base / "m.json", base / "in")
            settings = {"input_dir": str(base / "in"), "console_exe": str(base / "x.exe"), "console_config": str(config)}
            self.assertEqual(resolve_import(settings), (base / "in", base / "x.exe", config, base))
            for name in settings:
                with self.assertRaises(SystemExit):
                    resolve_import({**settings, name: ""})
            with self.assertRaises(SystemExit):
                resolve_import({**settings, "console_exe": str(base / "none.exe")})


def make_console_config_folder(folder: Path) -> None:
    (folder / "config").mkdir(parents=True, exist_ok=True)
    for name in ("csv_profiles.json", "tw230_mapping_merge.json"):
        (folder / "config" / name).write_text("{}", encoding="utf-8")


class ConsoleWorkdirTest(unittest.TestCase):
    def test_tool_folder_above_bin_like_staff_pcs(self) -> None:
        # 担当者の PC: ツール/bin/CsvBatchProcessor.exe と ツール/config/。GUI はツールのフォルダで起動している
        with tempfile.TemporaryDirectory() as folder:
            tool = Path(folder)
            make_console_config_folder(tool)
            self.assertEqual(console_workdir(tool / "bin" / "CsvBatchProcessor.exe"), tool)

    def test_exe_folder_when_config_is_beside_it(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            make_console_config_folder(Path(folder) / "bin")
            self.assertEqual(console_workdir(Path(folder) / "bin" / "CsvBatchProcessor.exe"), Path(folder) / "bin")

    def test_missing_mapping_fails(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "config").mkdir()
            (Path(folder) / "config" / "csv_profiles.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(SystemExit):
                console_workdir(Path(folder) / "bin" / "CsvBatchProcessor.exe")


def write_config(path: Path, input_dir: Path, sources=None, tw230=True) -> Path:
    sources = sources if sources is not None else [{"profileName": "ロジレス_mall", "inputPath": str(input_dir).replace("\\", "/")}]
    data = {"inputFolders": [], "inputSources": sources, "tw230Config": {"enabled": tw230, "connectionString": "Password=secret"}}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8-sig")
    return path


class ConsoleConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.input = self.base / "in"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_only_logiless_mall_from_the_same_folder(self) -> None:
        check_console_config(write_config(self.base / "ok.json", self.input), self.input)

    def test_other_malls_are_refused(self) -> None:
        # 他のモールの入力元があると、担当者が手で置いた CSV まで 15 分ごとに取り込んでしまう
        sources = [{"profileName": "ロジレス_mall", "inputPath": str(self.input)}, {"profileName": "amazon", "inputPath": "D:/amazon"}]
        with self.assertRaises(SystemExit):
            check_console_config(write_config(self.base / "c.json", self.input, sources), self.input)

    def test_different_folder_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            check_console_config(write_config(self.base / "c.json", self.base / "other"), self.input)

    def test_tw230_must_be_enabled(self) -> None:
        with self.assertRaises(SystemExit):
            check_console_config(write_config(self.base / "c.json", self.input, tw230=False), self.input)

    def test_unreadable_config_does_not_print_its_content(self) -> None:
        path = self.base / "broken.json"
        path.write_text("{Password=secret", encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            check_console_config(path, self.input)
        self.assertNotIn("secret", str(caught.exception.code))

    def test_broken_json_tells_where_without_content(self) -> None:
        # Windows のパスの \ を 1 つで書くと JSON として読めない。場所だけを出す
        path = self.base / "path.json"
        path.write_text('{\n  "connectionString": "Password=secret",\n  "inputPath": "D:\\Tools\\in"\n}', encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            check_console_config(path, self.input)
        message = str(caught.exception.code)
        self.assertIn("3 行", message)
        self.assertIn("Invalid \\escape", message)
        self.assertNotIn("secret", message)


class ConsoleImporterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.lines: list[str] = []
        self.log = type("Log", (), {"write": lambda _, text: self.lines.append(text)})()
        self.exe = Path("C:/Console/CsvBatchProcessor.Console.exe")
        self.csv = Path("C:/in/SalesOrderLine-1.csv")

    def importer(self, runner):
        return console_importer(self.exe, Path("C:/Console/mall.json"), self.log, Path("C:/Tool"), runner=runner)

    def test_runs_in_console_folder_with_config_and_no_stdin(self) -> None:
        seen = {}

        def runner(command, **kwargs):
            seen.update(kwargs, command=command)
            return subprocess.CompletedProcess(command, 0, "完了 Password=abc;".encode("utf-8"), b"")

        self.importer(runner)(self.csv)
        self.assertEqual(seen["command"], [str(self.exe), "--config", str(Path("C:/Console/mall.json"))])
        self.assertEqual(seen["cwd"], str(Path("C:/Tool")))  # csv_profiles.json などを作業フォルダから探すため
        self.assertIs(seen["stdin"], subprocess.DEVNULL)
        self.assertIn("完了", self.lines[-1])
        self.assertNotIn("abc", self.lines[-1])

    def test_nonzero_exit_fails_with_error_line(self) -> None:
        def runner(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, "開始\nTW230インサートエラー: 接続\n終了".encode("cp932"), b"")

        with self.assertRaises(SystemExit) as caught:
            self.importer(runner)(self.csv)
        self.assertIn("TW230インサートエラー", str(caught.exception.code))

    def test_timeout_and_missing_exe_fail(self) -> None:
        def slow(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 600)

        def missing(command, **kwargs):
            raise FileNotFoundError("no exe")

        for runner in (slow, missing):
            with self.assertRaises(SystemExit):
                self.importer(runner)(self.csv)

    def test_mask_secrets(self) -> None:
        self.assertEqual(mask_secrets("Server=x;User Id=sa;Password=p@ss;"), "Server=x;User Id=sa;Password=***;")


# Console の出力の抜粋（2026-12-04 MBAK リハーサル）。同じ結果が「 | 」区切りでもう一度出る
CONSOLE_SAMPLE = """info: CsvBatchProcessor.Core.Services.StoredProcedureService[0]
      区分,受注番号,注文番号,明細番号,WebCD,内容
      区分,受注番号,注文番号,明細数
      警告: NULL 値は集計またはその他の SET 演算で削除されました。
      成功,200885820,210619-20261204-0514723977,1
      引当,200885850,210619-20261204-0555623950,1,268947,引当が出来ませんでした。
      成功,200885850,210619-20261204-0555623950,1
      依頼主追記なし,200885890,249-0854022-3910237,,,送住所２が25文字を超えるため「宮崎　たかし様 ご依頼分」を追記していません。
      受注未作成,,210619-20261204-0901123786,,,受注が作成出来ませんでした。
      TW230データベースインサート完了 - 総件数: 13, 挿入: 13, 更新: 0, スキップ: 0, エラー: 0, 処理時間: 00:00
      注文番号検証完了: 総行数=13, エラー行数=0, 除外行数=0, 処理行数=13
      [CSV] 区分 | 受注番号 | 注文番号 | 明細番号 | WebCD | 内容
      成功 | 200885820 | 210619-20261204-0514723977 | 1
      引当 | 200885850 | 210619-20261204-0555623950 | 1 | 268947 | 引当が出来ませんでした。
"""



def weekend(day: date) -> bool:
    return day.weekday() >= 5


def imported(name: str, successes: int, warnings: int = 0) -> RunResult:
    lines = [f"成功,2008{i:05d},{name}-o{i},1" for i in range(successes)]
    lines += [f"引当,2009{i:05d},{name}-w{i},1,268947,引当が出来ませんでした。" for i in range(warnings)]
    return RunResult(csv_path=Path(f"SalesOrderLine-{name}.csv"), sp_report=parse_sp_results("\n".join(lines)))


class HoldReportTest(unittest.TestCase):
    """休業日の取込結果はためて、休業明けの営業日の 8:00 以降の最初の回でまとめて 1 通にする（2026-12-07 決定）。"""

    def test_holding_on_closed_days_and_before_eight_after_them(self) -> None:
        self.assertTrue(holding_reports(datetime(2026, 12, 5, 10, 2), weekend))  # 土曜
        self.assertTrue(holding_reports(datetime(2026, 12, 6, 23, 47), weekend))  # 日曜
        self.assertTrue(holding_reports(datetime(2026, 12, 7, 7, 47), weekend))  # 月曜の 8:00 前
        self.assertFalse(holding_reports(datetime(2026, 12, 7, 8, 2), weekend))  # 月曜の 8:00 以降
        self.assertFalse(holding_reports(datetime(2026, 12, 8, 0, 2), weekend))  # 火曜の夜中は今までどおり

    def test_closed_day_report_is_kept_not_sent(self) -> None:
        state: dict = {}
        notice, released = route_report(state, imported("a", 2, 1), datetime(2026, 12, 5, 10, 2), holding=True)
        self.assertIsNone(notice)
        self.assertFalse(released)
        held = state["held_reports"]
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["at"], "2026-12-05 10:02:00")
        self.assertEqual(held[0]["csv"], "SalesOrderLine-a.csv")
        self.assertEqual((len(held[0]["successes"]), len(held[0]["warnings"])), (2, 1))
        json.dumps(state, ensure_ascii=False)  # state.json に書ける

    def test_run_without_import_keeps_nothing(self) -> None:
        state: dict = {}
        self.assertEqual(route_report(state, RunResult(), datetime(2026, 12, 5, 10, 2), holding=True), (None, False))
        self.assertNotIn("held_reports", state)

    def test_first_business_run_sends_one_summary_with_its_own_result(self) -> None:
        state: dict = {}
        route_report(state, imported("a", 2, 1), datetime(2026, 12, 5, 10, 2), holding=True)
        route_report(state, imported("b", 1), datetime(2026, 12, 6, 21, 17), holding=True)
        notice, released = route_report(state, imported("c", 1, 1), datetime(2026, 12, 7, 8, 2), holding=False)
        self.assertTrue(released)
        message = notice["message"]
        self.assertIn("休業日の分のまとめ", message)
        self.assertIn("2026-12-05 10:02 〜 2026-12-07 08:02 の 3 回", message)
        self.assertIn("成功 4 件／警告・エラー 2 件", message)
        self.assertIn("引当 / 200900000 / a-w0 / 1 / 268947 / 引当が出来ませんでした。", message)
        lines = notice["csv"].decode("utf-8-sig").splitlines()
        self.assertEqual(lines[0], "区分,受注番号,注文番号,明細番号,WebCD,内容")
        self.assertEqual(len(lines), 1 + 6)
        self.assertEqual(notice["filename"], "so9610_result_held_20261205_1002-20261207_0802.csv")
        self.assertEqual(len(state["held_reports"]), 2)  # 消すのは送れてから

    def test_summary_is_sent_even_without_new_orders(self) -> None:
        state: dict = {}
        route_report(state, imported("a", 1), datetime(2026, 12, 6, 9, 2), holding=True)
        notice, released = route_report(state, RunResult(), datetime(2026, 12, 7, 8, 2), holding=False)
        self.assertTrue(released)
        self.assertIn("2026-12-06 09:02 〜 2026-12-06 09:02 の 1 回", notice["message"])
        self.assertIn("成功 1 件／警告・エラー 0 件", notice["message"])

    def test_business_day_without_held_is_unchanged(self) -> None:
        state: dict = {}
        result = imported("c", 1)
        notice, released = route_report(state, result, datetime(2026, 12, 8, 10, 2), holding=False)
        self.assertFalse(released)
        self.assertEqual(notice, build_import_report(result))


class SpReportTest(unittest.TestCase):
    def test_parses_like_the_gui_tabs(self) -> None:
        report = parse_sp_results(CONSOLE_SAMPLE)
        self.assertEqual(
            report.successes,
            [
                {"受注番号": "200885820", "注文番号": "210619-20261204-0514723977", "明細数": "1"},
                {"受注番号": "200885850", "注文番号": "210619-20261204-0555623950", "明細数": "1"},
            ],
        )
        self.assertEqual([row["区分"] for row in report.warnings], ["引当", "依頼主追記なし", "受注未作成"])
        self.assertEqual(report.warnings[2]["注文番号"], "210619-20261204-0901123786")
        self.assertEqual(report.warnings[0]["WebCD"], "268947")

    def test_report_message_and_csv(self) -> None:
        result = RunResult(csv_path=Path("SalesOrderLine-20261204150825.csv"), sp_report=parse_sp_results(CONSOLE_SAMPLE))
        notice = build_import_report(result)
        self.assertIn("成功 2 件／警告・エラー 3 件", notice["message"])
        self.assertIn("受注未作成 / - / 210619-20261204-0901123786 / - / - / 受注が作成出来ませんでした。", notice["message"])
        self.assertIn("200885820 / 210619-20261204-0514723977 / 1", notice["message"])
        self.assertEqual(notice["filename"], "so9610_result_SalesOrderLine-20261204150825.csv")
        lines = notice["csv"].decode("utf-8-sig").splitlines()
        self.assertEqual(lines[0], "区分,受注番号,注文番号,明細番号,WebCD,内容")
        self.assertIn("成功,200885820,210619-20261204-0514723977,,,明細数 1", lines)

    def test_long_lists_are_cut_in_the_message_but_not_in_the_csv(self) -> None:
        output = "\n".join(f"引当,1,o-{i},1,w,引当が出来ませんでした。" for i in range(25))
        notice = build_import_report(RunResult(csv_path=Path("a.csv"), sp_report=parse_sp_results(output)))
        self.assertIn("ほか 5 件は添付の CSV", notice["message"])
        self.assertEqual(len(notice["csv"].decode("utf-8-sig").splitlines()), 26)

    def test_no_report_when_nothing_was_imported(self) -> None:
        self.assertIsNone(build_import_report(RunResult()))

    def test_run_keeps_the_report(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / "in").mkdir()
            result = run(
                now=NOW, since=datetime(2026, 12, 3, 12, 0), until=datetime(2026, 12, 3, 12, 14), input_dir=base / "in",
                fetch_orders=lambda s, u: [sample_order(code="new-1")], read_states=lambda codes: {}, state={},
                import_csv=lambda path: parse_sp_results(CONSOLE_SAMPLE), archive_dir=base / "archive",
            )
            self.assertEqual(len(result.sp_report.successes), 2)

    def test_console_importer_returns_the_report(self) -> None:
        def runner(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, CONSOLE_SAMPLE.encode("cp932"), b"")

        log = type("Log", (), {"write": lambda self, text: None})()
        report = console_importer(Path("C:/t/bin/x.exe"), Path("C:/t/c.json"), log, Path("C:/t"), runner=runner)(Path("a.csv"))
        self.assertEqual(len(report.warnings), 3)


class ChatworkTest(unittest.TestCase):
    def test_uses_its_own_room_file_not_the_inventory_one(self) -> None:
        self.assertEqual(CHATWORK_FILE, "chatwork_logiless_mall.json")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / CHATWORK_FILE
            with self.assertRaises(SystemExit):  # 無ければ止める（要対応の通知が届かなくなるため）
                chatwork_config(path)
            path.write_text('{"api_token": "t", "room_id": "123"}', encoding="utf-8")
            self.assertEqual(chatwork_config(path)["room_id"], "123")


class ArchiveTest(unittest.TestCase):
    def test_prunes_only_old_csv(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder)
            (archive / "done").mkdir()
            old, recent = archive / "done" / "old.csv", archive / "done" / "recent.csv"
            old.write_bytes(b"x")
            recent.write_bytes(b"x")
            past = (NOW - timedelta(days=61)).timestamp()
            os.utime(old, (past, past))
            prune_archive(archive, NOW)
            self.assertFalse(old.exists())
            self.assertTrue(recent.exists())


if __name__ == "__main__":
    unittest.main()
