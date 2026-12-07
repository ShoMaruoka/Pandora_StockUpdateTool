"""受注（API）→ 受注明細 CSV。架空の受注で確かめる。"""
from __future__ import annotations

import csv
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from logiless_order_csv import (  # noqa: E402
    COLUMNS,
    OrderSkipped,
    build_rows,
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
