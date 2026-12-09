"""卸在庫チェックのファイル入力。現行 HTML の stockData・orderData と同じ検証になることを確かめる。"""
from __future__ import annotations

import math
import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from alert_files import (  # noqa: E402
    InputError,
    decode_text,
    japan_date,
    js_number,
    order_data,
    parse_delimited,
    read_stock_file,
    rk_value,
    stock_data,
)

HEAD = ["商品CD", "WebCD", "商品名", "規格", "仕入先CD", "仕入先名", "在庫横浜", "在庫八尾", "在庫八尾2", "在庫西"]
ORDER_HEAD = ["order-id", "order-item-id", "purchase-date", "sku", "product-name", "quantity-purchased", "shipment-status"]


def stock_row(code="123456", g="1", h="2", i="", j="", name="商品"):
    return ["4900000000000", code, name, "規格", "10", "仕入先", g, h, i, j]


def order_row(sku="123456", q="1", date="2026-12-02T01:10:27+00:00", item_id="1", status=""):
    return ["503-0000000-0000000", item_id, date, sku, "商品名", q, status]


class DelimitedTest(unittest.TestCase):
    def test_tab_is_chosen_from_first_line(self) -> None:
        self.assertEqual(parse_delimited("a\tb\r\n1\t2,3\n"), [["a", "b"], ["1", "2,3"]])

    def test_comma_quotes_and_blank_lines(self) -> None:
        text = '﻿a,b\n"x,""y""",2\n,\n"z",\n'
        self.assertEqual(parse_delimited(text), [["a", "b"], ['x,"y"', "2"], ["z", ""]])

    def test_unclosed_quote_is_an_error(self) -> None:
        with self.assertRaises(InputError):
            parse_delimited('a,b\n"x,1\n')

    def test_decode_bom_utf8_and_shift_jis(self) -> None:
        self.assertEqual(decode_text("在庫".encode("utf-8-sig")), "在庫")
        self.assertEqual(decode_text("在庫".encode("cp932")), "在庫")
        self.assertEqual(decode_text(b"\xff\xfe" + "在庫".encode("utf-16-le")), "在庫")


class StockDataTest(unittest.TestCase):
    def test_reads_columns_a_to_j(self) -> None:
        stock = stock_data([HEAD, stock_row(g="1,200", h="3")])
        g = stock["123456"]
        self.assertEqual((g["g"], g["h"], g["stock"], g["supplier"], g["jan"]), (1200, 3, 1203, "仕入先", "4900000000000"))

    def test_t08_blank_negative_and_decimal_are_unknown(self) -> None:
        for bad in ("", "-1", "1.5", "abc"):
            g = stock_data([HEAD, stock_row(g=bad, h="3")])["123456"]
            self.assertIsNone(g["g"], bad)
            self.assertIsNone(g["stock"], bad)

    def test_integer_like_numbers_are_accepted(self) -> None:
        self.assertEqual(stock_data([HEAD, stock_row(g="2.0", h="1e1")])["123456"]["stock"], 12)

    def test_t18_column_a_only_file_is_rejected(self) -> None:
        with self.assertRaises(InputError) as caught:
            stock_data([["商品CD"], ["4900000000000"]])
        self.assertIn("A～J列が想定と異なります", str(caught.exception))

    def test_header_is_case_insensitive(self) -> None:
        head = ["商品CD", "WEBCD"] + HEAD[2:]
        self.assertIn("123456", stock_data([head, stock_row()]))

    def test_duplicate_webcd_is_an_error(self) -> None:
        with self.assertRaises(InputError):
            stock_data([HEAD, stock_row(), stock_row()])

    def test_blank_webcd_rows_are_skipped(self) -> None:
        self.assertEqual(list(stock_data([HEAD, stock_row(code=""), stock_row(code=" 222222 ")])), ["222222"])

    def test_numeric_cells_from_excel(self) -> None:
        row = [4.9e12, 123456.0, "商品", "", 10.0, "仕入先", 3.0, 0.0, "", ""]
        g = stock_data([HEAD, row])["123456"]
        self.assertEqual((g["jan"], g["stock"]), ("4900000000000", 3))


class OrderDataTest(unittest.TestCase):
    def test_reads_and_converts_to_japan_date(self) -> None:
        data = order_data([ORDER_HEAD, order_row(date="2026-12-01T15:30:00+00:00", q="2")])
        self.assertEqual(data["rows"], [{"sku": "123456", "name": "商品名", "date": "2026-12-02", "q": 2}])

    def test_t11_cancelled_and_duplicate_item_are_removed(self) -> None:
        data = order_data(
            [
                ORDER_HEAD,
                order_row(item_id="1"),
                order_row(item_id="1"),
                order_row(item_id="2", status="Cancelled"),
                order_row(item_id="3", status="キャンセル済み"),
                order_row(item_id=""),
                order_row(item_id=""),
            ]
        )
        self.assertEqual(len(data["rows"]), 3)  # 明細ID 1 と、明細ID が空の 2 行
        self.assertEqual(data["cancelled"], 2)

    def test_missing_column_and_bad_quantity(self) -> None:
        with self.assertRaises(InputError) as caught:
            order_data([ORDER_HEAD[:5], ["1", "1", "2026-12-02", "123456", "x"]])
        self.assertIn("quantity-purchased", str(caught.exception))
        for bad in ("0", "1.5", "-1", "x"):
            with self.assertRaises(InputError):
                order_data([ORDER_HEAD, order_row(q=bad)])

    def test_status_columns_may_be_missing(self) -> None:
        head = ORDER_HEAD[:-1]
        self.assertEqual(len(order_data([head, order_row()[:-1]])["rows"]), 1)

    def test_bad_date_is_an_error(self) -> None:
        with self.assertRaises(InputError):
            japan_date("12/2/2026 xx")

    def test_dates_without_offset(self) -> None:
        self.assertEqual(japan_date("2026-12-02T23:30:00"), "2026-12-02")  # 日本時間とみなす
        self.assertEqual(japan_date("2026-12-02"), "2026-12-02")  # 日付だけは UTC の 0 時


class NumberTest(unittest.TestCase):
    def test_js_number(self) -> None:
        self.assertEqual(js_number("12"), 12)
        self.assertEqual(js_number(" 1e3 "), 1000)
        self.assertEqual(js_number("0x10"), 16)
        self.assertTrue(math.isnan(js_number("1,2")))
        self.assertTrue(math.isnan(js_number("inf")))
        self.assertTrue(math.isinf(js_number("Infinity")))

    def test_rk_values(self) -> None:
        self.assertEqual(rk_value((25 << 2) | 2), 25)  # 整数
        self.assertEqual(rk_value((1234 << 2) | 3), 12.34)  # 整数を 100 で割る
        self.assertEqual(rk_value(((-3) & 0xFFFFFFFF) & ~3 | 2), -1)  # 負の整数（算術シフト）
        high = struct.unpack("<II", struct.pack("<d", 1.5))[1]
        self.assertEqual(rk_value(high), 1.5)  # 浮動小数の上位 30 ビット


SAMPLE_XLS = ROOT / "docs" / "商品マスタ_A列のみ_20261209_103119.xls"


@unittest.skipUnless(SAMPLE_XLS.exists(), "12/9 の定番在庫ファイルが無い")
class SampleXlsTest(unittest.TestCase):
    """12/9 の検証用ファイル（リポジトリには入れない）。あるときだけ読む。"""

    def test_reads_regular_stock_file(self) -> None:
        stock = read_stock_file(SAMPLE_XLS)
        self.assertGreater(len(stock), 10000)
        first = next(iter(stock.values()))
        self.assertTrue(first["code"])
        self.assertTrue(first["name"])


if __name__ == "__main__":
    unittest.main()
