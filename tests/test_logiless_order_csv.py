"""受注（API）→ 受注明細 CSV。架空の受注で確かめる。"""
from __future__ import annotations

import csv
import io
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from business_day import closed_reason  # noqa: E402
from logiless_order_csv import (  # noqa: E402
    COLUMNS,
    OrderSkipped,
    build_rows,
    default_arrival_date,
    encode_csv,
    order_rows,
    to_cp932,
    write_atomic,
)

# 取込側リポジトリにある、画面から落とした本物の CSV（あれば列名を突き合わせる）
REAL_CSV = Path("D:/Git/Tools_rep/CSVLayoutCustomization/CsvBatchProcessor/test_data/logiless_mall/SalesOrderLine-20260903145737.csv")


def sample_order(**overrides) -> dict:
    order = {
        "code": "210619-20261202-0000000001",
        "document_date": "2026-12-02 00:00:00",
        "posting_date": "2026-12-02 00:00:00",
        "document_status": "WaitingForAllocation",
        "delivery_status": "WaitingForShipment",
        "delivery_method": "yamato_nekoposu",
        "ordered_at": "2026-12-02 13:52:00",
        "buyer_name1": "山田", "buyer_name2": "花子", "buyer_name_kana1": "やまだ", "buyer_name_kana2": "はなこ",
        "recipient_name1": "山田", "recipient_name2": "太郎", "recipient_name_kana1": "やまだ", "recipient_name_kana2": "たろう",
        "recipient_country": "JP", "recipient_post_code": "1000001", "recipient_prefecture": "東京都",
        "recipient_address1": "千代田区千代田", "recipient_address2": "1-1", "recipient_phone": "0300000000",
        "buyer_comment": "[配送日時指定:]\r\n\r\n[備考:]",
        "outbound_deliveries": [{"recipient_address3": "101号", "delivery_preferred_date": "2026-12-04", "delivery_preferred_time_zone": "19～21時"}],
        "lines": [
            {"code": "4505000001", "status": "WaitingForAllocation", "article_code": "1972748", "article_name": "セット", "price": 5800, "quantity": 2, "subtotal": 11600, "is_parent": 1, "is_child": 0},
            {"code": "4505000002", "status": "WaitingForAllocation", "article_code": "487816", "article_name": "子A", "price": 0, "quantity": 20, "subtotal": 0, "is_parent": 0, "is_child": 1},
            {"code": None, "status": "Allocated", "article_code": "309617x8", "article_name": "単品", "price": 1851.0, "quantity": 1, "subtotal": 1851, "is_parent": 0, "is_child": 0},
        ],
    }
    order.update(overrides)
    return order


class ColumnsTest(unittest.TestCase):
    def test_seventy_columns(self) -> None:
        self.assertEqual(len(COLUMNS), 70)
        self.assertEqual(len(set(COLUMNS)), 70)

    @unittest.skipUnless(REAL_CSV.exists(), "取込側リポジトリのテストデータが無い")
    def test_same_header_as_screen_download(self) -> None:
        with REAL_CSV.open(encoding="cp932", newline="") as handle:
            self.assertEqual(next(csv.reader(handle)), COLUMNS)

    def test_columns_used_by_import_profile_exist(self) -> None:
        # csv_profiles.json の ロジレス_mall の reorder / merge / get_pref_code と、行フィルタの 子明細
        used = [
            "受注コード", "受注日時", "商品コード", "数量", "販売単価", "お届け先名1", "お届け先名2", "お届け先名かな1",
            "お届け先名かな2", "お届け先 郵便番号", "お届け先 都道府県", "お届け先 住所1", "お届け先 住所2", "お届け先 住所3",
            "お届け先 電話番号", "購入者による備考", "お届け希望日", "お届け希望時間帯", "購入者名1", "購入者名2", "配送方法", "子明細",
        ]
        for column in used:
            self.assertIn(column, COLUMNS)


class OrderRowsTest(unittest.TestCase):
    def test_one_row_per_line_with_parent_and_child(self) -> None:
        rows = order_rows(sample_order())
        self.assertEqual(len(rows), 3)
        self.assertEqual([(r["親明細"], r["子明細"]) for r in rows], [("1", "0"), ("0", "1"), ("0", "0")])
        self.assertEqual([r["商品コード"] for r in rows], ["1972748", "487816", "309617x8"])
        self.assertEqual([r["数量"] for r in rows], ["2", "20", "1"])
        self.assertEqual([r["販売単価"] for r in rows], ["5800", "0", "1851"])

    def test_header_values(self) -> None:
        row = order_rows(sample_order())[0]
        self.assertEqual(row["受注コード"], "210619-20261202-0000000001")
        self.assertEqual(row["伝票日付"], "2026-12-02")
        self.assertEqual(row["伝票ステータス"], "引当待ち")
        self.assertEqual(row["配送ステータス"], "出荷待ち")
        self.assertEqual(row["配送方法"], "ヤマト運輸 ネコポス")  # SO9610 は「ネコポス」を含むかを見る
        self.assertEqual(row["お届け先 住所3"], "101号")
        self.assertEqual(row["お届け希望日"], "2026-12-04")
        self.assertEqual(row["お届け希望時間帯"], "19～21時")
        self.assertEqual(row["受注日時"], "2026-12-02 13:52:00")
        self.assertEqual(row["受注明細ステータス"], "引当待ち")
        self.assertEqual(order_rows(sample_order())[2]["受注明細ステータス"], "引当済み")

    def test_sagawa(self) -> None:
        self.assertEqual(order_rows(sample_order(delivery_method="sagawa"))[0]["配送方法"], "佐川急便 飛脚宅配便")

    def test_unknown_delivery_method_is_skipped(self) -> None:
        with self.assertRaises(OrderSkipped):
            order_rows(sample_order(delivery_method="japanpost"))

    def test_conflicting_deliveries_are_skipped(self) -> None:
        deliveries = [{"delivery_preferred_date": "2026-12-04"}, {"delivery_preferred_date": "2026-12-05"}]
        with self.assertRaises(OrderSkipped):
            order_rows(sample_order(outbound_deliveries=deliveries))

    def test_no_delivery_leaves_blank(self) -> None:
        row = order_rows(sample_order(outbound_deliveries=[]))[0]
        self.assertEqual(row["お届け希望日"], "")

    def test_build_rows_keeps_others(self) -> None:
        rows, skipped = build_rows([sample_order(code="x", delivery_method="?"), sample_order(code="y")])
        self.assertEqual({r["受注コード"] for r in rows}, {"y"})
        self.assertEqual(len(skipped), 1)
        self.assertIn("x", skipped[0])


def closed(company=()):
    """土日・祝日（jpholiday）と、渡した会社休業日を休業日にする。"""
    return lambda day: closed_reason(day, lambda d: d in company) is not None


def no_date(**overrides) -> dict:
    deliveries = [{"recipient_address3": "101号", "delivery_preferred_date": None, "delivery_preferred_time_zone": None}]
    return sample_order(outbound_deliveries=deliveries, **overrides)


class DefaultArrivalTest(unittest.TestCase):
    """着日指定が無い受注の着日（2026-12-08 担当者の要望）。
    営業日の 14:00 より前の注文はその日に出荷、14:00 以降と休業日の注文は次の営業日に出荷し、着日は出荷日の翌日。
    着日は土曜・祝日でもよい。14:00 ちょうどは翌日扱い。基準はモールの注文日時。"""

    def arrival(self, text: str, company=()) -> date:
        return default_arrival_date(datetime.strptime(text, "%Y-%m-%d %H:%M"), closed(company))

    def test_examples_from_the_request(self) -> None:
        self.assertEqual(self.arrival("2026-12-08 14:00"), date(2026, 12, 10))  # 火曜 14:00 → 水曜出荷
        self.assertEqual(self.arrival("2026-12-11 14:00"), date(2026, 12, 15))  # 金曜 14:00 → 月曜出荷
        self.assertEqual(self.arrival("2026-12-13 10:00"), date(2026, 12, 15))  # 日曜 → 月曜出荷

    def test_before_two_ships_the_same_day(self) -> None:
        self.assertEqual(self.arrival("2026-12-08 13:59"), date(2026, 12, 9))
        self.assertEqual(self.arrival("2026-12-11 13:59"), date(2026, 12, 12))  # 金曜の昼までは土曜着

    def test_saturday_order_ships_on_monday(self) -> None:
        self.assertEqual(self.arrival("2026-12-12 09:00"), date(2026, 12, 15))

    def test_public_holiday_and_company_holiday_are_skipped(self) -> None:
        # 2026-11-23（月）は勤労感謝の日。土曜の注文は火曜出荷、水曜着
        self.assertEqual(self.arrival("2026-11-21 09:00"), date(2026, 11, 25))
        # 会社休業日（T007CM休業日）も出荷しない
        # 12/29（火）15:00。12/30・31 は会社休業日、1/1 は元日、1/2・3 は土日なので 1/4（月）出荷
        self.assertEqual(self.arrival("2026-12-29 15:00", company={date(2026, 12, 30), date(2026, 12, 31)}), date(2027, 1, 5))
        self.assertEqual(self.arrival("2026-12-28 15:00", company={date(2026, 12, 29)}), date(2026, 12, 31))

    def test_arrival_may_be_a_holiday(self) -> None:
        # 金曜 11/20 の午前の注文は金曜出荷、土曜着（着日は休業日でもよい）
        self.assertEqual(self.arrival("2026-11-20 09:00"), date(2026, 11, 21))

    def test_rows_get_the_date_only_when_none_was_chosen(self) -> None:
        row = order_rows(no_date(ordered_at="2026-12-08 14:00:00"), closed())[0]
        self.assertEqual(row["お届け希望日"], "2026-12-10")
        chosen = order_rows(sample_order(ordered_at="2026-12-08 14:00:00"), closed())[0]
        self.assertEqual(chosen["お届け希望日"], "2026-12-04")  # お客様の指定はそのまま
        no_delivery = order_rows(sample_order(outbound_deliveries=[], ordered_at="2026-12-08 09:00:00"), closed())[0]
        self.assertEqual(no_delivery["お届け希望日"], "2026-12-09")

    def test_without_calendar_or_order_time_the_date_stays_blank(self) -> None:
        # 休業日が分からないときと、注文日時が読めないときは空のまま（SO9610 が実行日の翌日にする）
        self.assertEqual(order_rows(no_date())[0]["お届け希望日"], "")
        self.assertEqual(order_rows(no_date(ordered_at=""), closed())[0]["お届け希望日"], "")

    def test_late_resolved_order_counts_from_the_import_time(self) -> None:
        # 住所待ちで保留した仮注文。月曜 10:00 の注文が木曜 11:00 に解消したら、火曜着ではなく金曜着
        late = no_date(ordered_at="2026-12-07 10:00:00")
        self.assertEqual(order_rows(late, closed(), datetime(2026, 12, 10, 11, 0))[0]["お届け希望日"], "2026-12-11")
        # 前日の夜の注文を日付が変わってから取り込んでも、着日が先なら注文日時のまま
        night = no_date(ordered_at="2026-12-07 23:59:00")
        self.assertEqual(order_rows(night, closed(), datetime(2026, 12, 8, 0, 2))[0]["お届け希望日"], "2026-12-09")

    def test_build_rows_passes_the_calendar(self) -> None:
        rows, _ = build_rows([no_date(ordered_at="2026-12-13 10:00:00")], closed())
        self.assertEqual({row["お届け希望日"] for row in rows}, {"2026-12-15"})


class EncodeTest(unittest.TestCase):
    def test_cp932_crlf_all_quoted_and_readable(self) -> None:
        payload, replaced = encode_csv(order_rows(sample_order()))
        self.assertEqual(replaced, 0)
        self.assertTrue(payload.startswith('"受注コード","親受注コード"'.encode("cp932")))
        text = payload.decode("cp932")
        rows = list(csv.DictReader(io.StringIO(text, newline="")))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["購入者による備考"], "[配送日時指定:]\r\n\r\n[備考:]")
        self.assertIn("\r\n", text)

    def test_characters_outside_cp932(self) -> None:
        self.assertEqual(to_cp932("10〜12時"), ("10～12時", 0))  # 波ダッシュは CP932 の全角チルダへ
        self.assertEqual(to_cp932("ケーキ🍰"), ("ケーキ?", 1))

    def test_write_atomic_leaves_no_temp(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = write_atomic(Path(folder), "SalesOrderLine-20261202160000.csv", b"x")
            self.assertEqual(path.read_bytes(), b"x")
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["SalesOrderLine-20261202160000.csv"])


if __name__ == "__main__":
    unittest.main()
