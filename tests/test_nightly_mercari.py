"""メルカリ在庫更新の本体。外部（メルカリ・販売管理・ロジレス・Chatwork）には接続しない。"""
from __future__ import annotations

import csv
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))

import nightly_mercari  # noqa: E402
from mercari_products import ListUnavailable, load_counts, save_counts  # noqa: E402
from mercari_shops import ApiRejected  # noqa: E402

NOW = datetime(2026, 12, 10, 16, 0, 0)
STAMP = "20261210_160000"


def variant(sku, stock, name="商品"):
    return {"sku": sku, "stock": stock, "name": name, "variant_id": "v" + sku, "product_id": "p" + sku}


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


class Fakes:
    """run に渡す偽物。呼ばれた中身を残す。"""

    def __init__(self, variants=None, wholesale=None, free=None):
        self.variants = variants if variants is not None else [variant("307679", 1), variant("263860", 4), variant("999999", 3)]
        # 倉庫の在庫の合計（No.48 から ÷2 しない）。307679 → 2、263860 → 2（ロジレス 2 を足して 4）、111111 → 0。
        self.wholesale = wholesale or {
            "307679": {120: 2},
            "263860": {120: 2},
            "111111": {120: 0},
        }
        self.free = free if free is not None else {"263860": 2}
        self.batches = []
        self.ones = []
        self.notices = []
        self.quotes_asked = []
        self.regular_asked = []
        self.batch_error = None

    def fetch_wholesale(self):
        return self.wholesale

    def fetch_free(self):
        return self.free

    def fetch_variants(self):
        if isinstance(self.variants, BaseException):
            raise self.variants
        return list(self.variants)

    def send_batch(self, batch):
        if self.batch_error is not None:
            error = self.batch_error(batch)
            if error is not None:
                raise error
        self.batches.append([dict(item) for item in batch])

    def send_one(self, item):
        self.ones.append(dict(item))

    def fetch_quotes(self, numbers):
        self.quotes_asked.append(list(numbers))
        return {}

    def fetch_regular(self, webcds):
        self.regular_asked.append(list(webcds))
        return {}

    def notify(self, notice):
        self.notices.append(notice)


class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.out = Path(self.folder.name)
        self.counts = self.out / "mercari_counts.json"

    def tearDown(self) -> None:
        self.folder.cleanup()

    def run_job(self, fakes: Fakes, **options) -> int:
        params = dict(
            dry_run=False,
            fetch_wholesale=fakes.fetch_wholesale,
            fetch_free=fakes.fetch_free,
            fetch_variants=fakes.fetch_variants,
            send_batch=fakes.send_batch,
            send_one=fakes.send_one,
            fetch_quotes=fakes.fetch_quotes,
            fetch_regular=fakes.fetch_regular,
            notify=fakes.notify,
            counts_path=self.counts,
            now=NOW,
        )
        params.update(options)
        with redirect_stdout(io.StringIO()) as printed:
            code = nightly_mercari.run(self.out, **params)
        self.printed = printed.getvalue()
        return code

    def audit(self) -> dict:
        return {row["商品管理コード"]: row for row in read_csv(self.out / f"mercari_audit_{STAMP}.csv")}

    def test_full_run_sends_changed_only(self) -> None:
        fakes = Fakes()
        self.assertEqual(self.run_job(fakes), 0)
        self.assertEqual(fakes.batches, [[{"sku": "307679", "quantity": 2}]])
        audit = self.audit()
        self.assertEqual(audit["307679"]["送るかどうか"], "送る")
        self.assertEqual(audit["263860"]["送るかどうか"], "送らない")
        self.assertEqual(audit["263860"]["備考"], "同数")
        self.assertEqual(audit["999999"]["備考"], "数量が決まらない")
        self.assertEqual(audit["999999"]["更新後数量"], "3")
        self.assertEqual([row["商品管理コード"] for row in read_csv(self.out / f"mercari_sent_{STAMP}.csv")], ["307679"])
        self.assertEqual(len(fakes.notices), 1)
        self.assertTrue(fakes.notices[0]["message"].startswith("メルカリ在庫更新が完了しました。更新 1 件。"))
        self.assertEqual(fakes.notices[0]["filename"], f"mercari_updated_{STAMP}.csv")
        self.assertEqual(load_counts(self.counts), {"variants": 3})

    def test_dry_run_sends_nothing_and_saves_preview(self) -> None:
        fakes = Fakes()
        self.assertEqual(self.run_job(fakes, dry_run=True, notify=None), 0)
        self.assertEqual(fakes.batches, [])
        self.assertEqual(fakes.ones, [])
        self.assertEqual(fakes.notices, [])
        self.assertTrue((self.out / f"mercari_updated_{STAMP}.csv").exists())
        self.assertEqual(self.audit()["307679"]["送るかどうか"], "送る")

    def test_list_unavailable_fails_without_sending(self) -> None:
        fakes = Fakes(variants=ListUnavailable("商品一覧を最後まで読めませんでした"))
        self.assertEqual(self.run_job(fakes), 1)
        self.assertEqual(fakes.batches, [])
        self.assertIn("メルカリ在庫更新が失敗しました。", fakes.notices[0]["message"])
        self.assertIn("商品一覧を最後まで読めませんでした", fakes.notices[0]["message"])
        self.assertEqual(load_counts(self.counts), {})

    def test_count_drop_fails_and_keeps_previous_count(self) -> None:
        save_counts(self.counts, 100)
        fakes = Fakes()
        self.assertEqual(self.run_job(fakes), 1)
        self.assertEqual(fakes.batches, [])
        self.assertIn("10% 以上減って", fakes.notices[0]["message"])
        self.assertEqual(load_counts(self.counts), {"variants": 100})

    def test_duplicated_code_is_not_sent(self) -> None:
        fakes = Fakes(variants=[variant("307679", 1), variant("307679", 1), variant("263860", 1)])
        self.assertEqual(self.run_job(fakes), 0)
        self.assertEqual(fakes.batches, [[{"sku": "263860", "quantity": 4}]])
        rows = read_csv(self.out / f"mercari_audit_{STAMP}.csv")
        self.assertEqual([row["備考"] for row in rows if row["商品管理コード"] == "307679"], ["重複", "重複"])

    def test_held_is_not_sent_and_notified_separately(self) -> None:
        fakes = Fakes(variants=[variant("111111", 10), variant("307679", 1)])
        self.assertEqual(self.run_job(fakes), 0)
        self.assertEqual(fakes.batches, [[{"sku": "307679", "quantity": 2}]])
        self.assertEqual(self.audit()["111111"]["備考"], "急減")
        self.assertEqual([notice["filename"] for notice in fakes.notices], [f"mercari_updated_{STAMP}.csv", f"mercari_held_{STAMP}.csv"])

    def test_rejected_sku_is_skipped_and_reported(self) -> None:
        fakes = Fakes(variants=[variant("307679", 1), variant("111111", 5)])
        fakes.batch_error = lambda batch: ApiRejected("NOT_FOUND", "x") if any(item["sku"] == "111111" for item in batch) else None
        self.assertEqual(self.run_job(fakes), 0)
        self.assertEqual(fakes.batches, [[{"sku": "307679", "quantity": 2}]])
        rejected = read_csv(self.out / f"mercari_rejected_{STAMP}.csv")
        self.assertEqual([(row["商品管理コード"], row["理由"]) for row in rejected], [("111111", "NOT_FOUND x")])
        self.assertEqual(fakes.notices[-1]["filename"], f"mercari_rejected_{STAMP}.csv")

    def test_too_many_rejected_fails(self) -> None:
        variants = [variant(str(200000 + i), 5) for i in range(30)]
        wholesale = {str(200000 + i): {120: 2} for i in range(30)}
        fakes = Fakes(variants=variants, wholesale=wholesale, free={})
        fakes.batch_error = lambda batch: ApiRejected("NOT_FOUND", "x")
        self.assertEqual(self.run_job(fakes), 1)
        self.assertIn("20 件を超えた", fakes.notices[0]["message"])
        self.assertIn("未送信", fakes.notices[0]["message"])

    def test_error_midway_keeps_sent_and_fails(self) -> None:
        variants = [variant(str(200000 + i), 5) for i in range(30)]
        wholesale = {str(200000 + i): {120: 2} for i in range(30)}
        fakes = Fakes(variants=variants, wholesale=wholesale, free={})
        fakes.batch_error = lambda batch: SystemExit("メルカリに接続できませんでした") if batch[0]["sku"] == "200020" else None
        self.assertEqual(self.run_job(fakes), 1)
        self.assertEqual(len(read_csv(self.out / f"mercari_sent_{STAMP}.csv")), 20)
        message = fakes.notices[0]["message"]
        self.assertIn("送った件数 20", message)
        self.assertIn("未送信 10 件", message)

    def test_sku_sends_only_that_one(self) -> None:
        fakes = Fakes(variants=[variant("307679", 1), variant("111111", 5)])
        self.assertEqual(self.run_job(fakes, sku="307679"), 0)
        self.assertEqual(fakes.ones, [{"sku": "307679", "quantity": 2}])
        self.assertEqual(fakes.batches, [])
        self.assertEqual(self.audit()["111111"]["送るかどうか"], "送らない")
        self.assertIn("更新 1 件", fakes.notices[0]["message"])

    def test_sku_that_is_undecided_fails(self) -> None:
        fakes = Fakes()
        self.assertEqual(self.run_job(fakes, sku="999999"), 1)
        self.assertEqual(fakes.ones, [])

    def test_sku_that_is_unchanged_succeeds_without_sending(self) -> None:
        fakes = Fakes()
        self.assertEqual(self.run_job(fakes, sku="263860"), 0)
        self.assertEqual(fakes.ones, [])

    def test_quote_numbers_are_asked(self) -> None:
        fakes = Fakes(variants=[variant("2003739", 3), variant("307679", 1)])
        self.run_job(fakes, dry_run=True, notify=None)
        self.assertEqual(fakes.quotes_asked, [["2003739"]])
        self.assertEqual(self.audit()["2003739"]["備考"], "数量が決まらない")

    def test_zeroed_irregular_is_notified(self) -> None:
        fakes = Fakes(variants=[variant("111111", 3)])
        fakes.fetch_regular = lambda webcds: (fakes.regular_asked.append(list(webcds)), {"111111": 2})[1]
        self.assertEqual(self.run_job(fakes), 0)
        self.assertEqual(fakes.regular_asked, [["111111"]])
        self.assertEqual(fakes.notices[-1]["filename"], f"mercari_zeroed_{STAMP}.csv")

    def test_nothing_to_send_still_notifies(self) -> None:
        fakes = Fakes(variants=[variant("263860", 4)])
        self.assertEqual(self.run_job(fakes), 0)
        self.assertEqual(fakes.batches, [])
        self.assertEqual(fakes.notices[0]["message"].split(" 処理時間")[0], "メルカリ在庫更新が完了しました。更新 0 件。")


class MainTest(unittest.TestCase):
    def test_closed_day_does_nothing(self) -> None:
        with mock.patch.object(nightly_mercari, "_closed_today", return_value="土曜"), mock.patch.object(
            nightly_mercari, "_load_client"
        ) as load, mock.patch.object(nightly_mercari, "_notify") as notify, redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(nightly_mercari._main([]), 0)
        load.assert_not_called()
        notify.assert_not_called()
        self.assertIn("skip 休業日（土曜）", printed.getvalue())

    def test_bad_settings_fails_and_notifies(self) -> None:
        with mock.patch.object(nightly_mercari, "_closed_today", return_value=None), mock.patch.object(
            nightly_mercari, "_load_client", side_effect=SystemExit("settings.json の MERCARI_SHOPS_ENV に production か sandbox を書いてください。")
        ), mock.patch.object(nightly_mercari, "_notify") as notify, redirect_stdout(io.StringIO()):
            self.assertEqual(nightly_mercari._main([]), 1)
        message = notify.call_args[0][0]["message"]
        self.assertTrue(message.startswith("メルカリ在庫更新が失敗しました。"))
        self.assertIn("MERCARI_SHOPS_ENV", message)

    def test_bad_settings_in_dry_run_does_not_notify(self) -> None:
        with mock.patch.object(nightly_mercari, "_closed_today", return_value=None), mock.patch.object(
            nightly_mercari, "_load_client", side_effect=SystemExit("x")
        ), mock.patch.object(nightly_mercari, "_notify") as notify, redirect_stdout(io.StringIO()):
            self.assertEqual(nightly_mercari._main(["--dry-run"]), 1)
        notify.assert_not_called()

    def test_force_skips_business_day(self) -> None:
        with mock.patch.object(nightly_mercari, "_closed_today") as closed, mock.patch.object(
            nightly_mercari, "_load_client", side_effect=SystemExit("x")
        ), mock.patch.object(nightly_mercari, "_notify"), redirect_stdout(io.StringIO()):
            nightly_mercari._main(["--force", "--dry-run"])
        closed.assert_not_called()



class ShipKindRunTest(RunTest):
    """No.48: Amazon の配送パターンの表で配送区分を決める。"""

    def save(self, groups, created=NOW):
        import ship_kind

        path = self.out / "amazon_ship_groups.json"
        ship_kind.save_table(path, groups, created)
        return path

    def fakes(self):
        return Fakes(
            variants=[variant("307679", 50), variant("263860", 1), variant("263860x2", 1), variant("499119", 1)],
            wholesale={
                "307679": {120: 3},
                "263860": {120: 2, 405: 8},
                "499119": {120: 1, 150: 4},
            },
            free={},
        )

    def test_kinds_from_amazon_table(self) -> None:
        table = self.save({"307679": "メーカー直送（宅配便）", "263860": "倉庫（メール便）", "263860x5": "移行された配送パターン（倉庫-宅配便）"})
        fakes = self.fakes()
        self.assertEqual(self.run_job(fakes, ship_table_path=table), 0)
        sent = {item["sku"]: item["quantity"] for batch in fakes.batches for item in batch}
        # 263860 はメール便（同じ SKU）で 大阪第２ の 8 を入れない。263860x2 は WebCD で分かれたので宅配便（10÷2=5）。
        # 499119 は Amazon に無いので宅配便（5 倉庫）。307679 はメーカー直送で送らず、急減にもしない。
        self.assertEqual(sent, {"263860": 2, "263860x2": 5, "499119": 5})
        audit = self.audit()
        self.assertEqual(audit["307679"]["送るかどうか"], "送らない（メーカー直送）")
        self.assertEqual(audit["307679"]["更新後数量"], "50")
        self.assertEqual(audit["307679"]["配送区分"], "メーカー直送（同じ SKU）")
        self.assertEqual(audit["263860"]["配送区分"], "メール便（同じ SKU）")
        self.assertEqual(audit["263860x2"]["配送区分"], "宅配便（WebCD で区分が分かれた）")
        self.assertEqual(audit["499119"]["配送区分"], "宅配便（Amazon に無い）")
        self.assertIn("direct 1", self.printed)
        self.assertNotIn("急減", fakes.notices[0]["message"])

    def test_missing_table_fails_and_sends_nothing(self) -> None:
        fakes = self.fakes()
        self.assertEqual(self.run_job(fakes, ship_table_path=self.out / "amazon_ship_groups.json"), 1)
        self.assertEqual(fakes.batches, [])
        self.assertIn("配送パターンの表がありません", fakes.notices[0]["message"])

    def test_old_table_fails(self) -> None:
        table = self.save({"307679": ""}, created=datetime(2026, 12, 3, 15, 59))
        fakes = self.fakes()
        self.assertEqual(self.run_job(fakes, ship_table_path=table), 1)
        self.assertEqual(fakes.batches, [])
        self.assertIn("古すぎます", fakes.notices[0]["message"])

    def test_sku_option_on_direct_succeeds_without_sending(self) -> None:
        table = self.save({"307679": "メーカー直送（宅配便）"})
        fakes = self.fakes()
        self.assertEqual(self.run_job(fakes, ship_table_path=table, sku="307679"), 0)
        self.assertEqual(fakes.ones, [])
        self.assertIn("メーカー直送のため送りません", self.printed)


if __name__ == "__main__":
    unittest.main()
