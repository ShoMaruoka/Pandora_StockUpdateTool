"""メルカリの商品一覧の読み取りと、在庫数の送信の組み立て。外部APIには接続しない。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))

from mercari_products import (  # noqa: E402
    BATCH_SIZE,
    MAX_REJECTED,
    PAGE_SIZE,
    ListUnavailable,
    TooManyRejected,
    check_count,
    load_counts,
    read_all,
    save_counts,
    send_all,
)
from mercari_products import fetch_page, send_batch, send_one  # noqa: E402
from mercari_shops import ApiRejected  # noqa: E402


def page(products, has_next=False, cursor=""):
    return {"products": products, "has_next": has_next, "end_cursor": cursor}


def product(pid, name, *variants):
    return {"id": pid, "name": name, "variants": [{"id": vid, "skuCode": sku, "stockQuantity": qty} for vid, sku, qty in variants]}


class ReadAllTest(unittest.TestCase):
    def test_reads_every_page_with_cursor(self) -> None:
        pages = {
            None: page([product("p1", "A", ("v1", "307679", 3))], True, "c1"),
            "c1": page([product("p2", "B", ("v2", "263860", 0), ("v3", "", 5))], True, "c2"),
            "c2": page([product("p3", "C", ("v4", "111111x2", 1))]),
        }
        calls = []

        def fetch(after, first):
            calls.append((after, first))
            return pages[after]

        rows = read_all(fetch)
        self.assertEqual(calls, [(None, PAGE_SIZE), ("c1", PAGE_SIZE), ("c2", PAGE_SIZE)])
        self.assertEqual(PAGE_SIZE, 200)
        self.assertEqual(
            rows,
            [
                {"sku": "307679", "stock": 3, "name": "A", "variant_id": "v1", "product_id": "p1"},
                {"sku": "263860", "stock": 0, "name": "B", "variant_id": "v2", "product_id": "p2"},
                {"sku": "", "stock": 5, "name": "B", "variant_id": "v3", "product_id": "p2"},
                {"sku": "111111x2", "stock": 1, "name": "C", "variant_id": "v4", "product_id": "p3"},
            ],
        )

    def test_failure_in_the_middle_gives_no_list(self) -> None:
        def fetch(after, first):
            if after is None:
                return page([product("p1", "A", ("v1", "307679", 3))], True, "c1")
            raise SystemExit("メルカリの商品一覧を読めませんでした")

        with self.assertRaises(ListUnavailable):
            read_all(fetch)

    def test_next_page_without_cursor_is_unavailable(self) -> None:
        def fetch(after, first):
            return page([product("p1", "A", ("v1", "307679", 3))], True, "")

        with self.assertRaises(ListUnavailable):
            read_all(fetch)

    def test_same_cursor_again_is_unavailable(self) -> None:
        def fetch(after, first):
            return page([product("p1", "A", ("v1", "307679", 3))], True, "c1")

        with self.assertRaises(ListUnavailable):
            read_all(fetch)


class CountTest(unittest.TestCase):
    def test_first_time_is_not_compared(self) -> None:
        self.assertEqual(check_count(10, {}), "")

    def test_ten_percent_drop_is_unavailable(self) -> None:
        self.assertNotEqual(check_count(90, {"variants": 100}), "")
        self.assertEqual(check_count(91, {"variants": 100}), "")
        self.assertEqual(check_count(150, {"variants": 100}), "")

    def test_save_and_load(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mercari_counts.json"
            self.assertEqual(load_counts(path), {})
            save_counts(path, 123)
            self.assertEqual(load_counts(path), {"variants": 123})

    def test_broken_file_is_first_time(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mercari_counts.json"
            path.write_text("{", encoding="utf-8")
            self.assertEqual(load_counts(path), {})


def items(n, start=0):
    return [{"sku": f"{100000 + i}", "quantity": i % 5} for i in range(start, start + n)]


class SendAllTest(unittest.TestCase):
    def test_sends_twenty_at_a_time(self) -> None:
        batches = []
        sent = []
        result = send_all(items(45), lambda batch: batches.append(list(batch)), on_sent=sent.extend)
        self.assertEqual(BATCH_SIZE, 20)
        self.assertEqual([len(batch) for batch in batches], [20, 20, 5])
        self.assertEqual(len(sent), 45)
        self.assertEqual(result.sent, 45)
        self.assertEqual(result.rejected, [])

    def test_not_found_batch_is_resent_one_by_one(self) -> None:
        bad = "100003"
        batches = []

        def send(batch):
            batches.append([row["sku"] for row in batch])
            if any(row["sku"] == bad for row in batch):
                raise ApiRejected("NOT_FOUND", "product variant not found")

        sent = []
        rejected = []
        result = send_all(items(5), send, on_sent=sent.extend, on_rejected=rejected.append)
        self.assertEqual(batches[0], ["100000", "100001", "100002", "100003", "100004"])
        self.assertEqual(batches[1:], [["100000"], ["100001"], ["100002"], ["100003"], ["100004"]])
        self.assertEqual([row["sku"] for row in sent], ["100000", "100001", "100002", "100004"])
        self.assertEqual([(row["sku"], reason) for row, reason in rejected], [(bad, "NOT_FOUND product variant not found")])
        self.assertEqual(result.sent, 4)
        self.assertEqual(len(result.rejected), 1)

    def test_bad_user_input_is_rejected_too(self) -> None:
        def send(batch):
            raise ApiRejected("BAD_USER_INPUT", "invalid")

        result = send_all(items(2), send, on_sent=lambda rows: None)
        self.assertEqual(result.sent, 0)
        self.assertEqual(len(result.rejected), 2)

    def test_too_many_rejected_stops(self) -> None:
        calls = []

        def send(batch):
            calls.append(len(batch))
            raise ApiRejected("NOT_FOUND", "x")

        with self.assertRaises(TooManyRejected) as caught:
            send_all(items(40), send, on_sent=lambda rows: None)
        self.assertEqual(MAX_REJECTED, 20)
        self.assertEqual(caught.exception.sent, 0)
        self.assertEqual(len(caught.exception.rejected), MAX_REJECTED + 1)
        # 21 件目で止まり、それより後は送らない。
        self.assertEqual(sum(1 for size in calls if size == 1), MAX_REJECTED + 1)

    def test_other_errors_stop_and_keep_sent_count(self) -> None:
        def send(batch):
            if batch[0]["sku"] == "100020":
                raise SystemExit("メルカリに接続できませんでした")

        sent = []
        with self.assertRaises(SystemExit):
            send_all(items(45), send, on_sent=sent.extend)
        self.assertEqual(len(sent), 20)

    def test_nothing_to_send(self) -> None:
        result = send_all([], lambda batch: self.fail("送らない"), on_sent=lambda rows: None)
        self.assertEqual(result.sent, 0)


class FakeCall:
    """call(client, query, variables) の偽物。応答を順に返し、受け取った中身を残す。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, client, query, variables=None):
        self.calls.append((query, variables))
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item, {"cost": "1", "remaining": "9999"}


CLIENT = {"env": "sandbox", "url": "https://example.invalid", "access_token": "t", "client_name": "PANDORA"}


class RealCallsTest(unittest.TestCase):
    def test_fetch_page_reads_variants_and_page_info(self) -> None:
        call = FakeCall(
            {
                "products": {
                    "edges": [{"node": {"id": "p1", "name": "A", "variants": [{"id": "v1", "skuCode": "307679", "stockQuantity": 3}]}}],
                    "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                }
            }
        )
        result = fetch_page(CLIENT, None, 200, call=call)
        self.assertEqual(result["has_next"], True)
        self.assertEqual(result["end_cursor"], "c1")
        self.assertEqual(result["products"][0]["variants"][0]["skuCode"], "307679")
        query, variables = call.calls[0]
        self.assertIn("products(first: $first, after: $after)", query)
        self.assertIn("skuCode", query)
        self.assertIn("stockQuantity", query)
        self.assertEqual(variables, {"first": 200, "after": None})

    def test_send_batch_sends_only_stock_quantity_by_sku_code(self) -> None:
        call = FakeCall({"updateProductVariants": {"productVariants": [{"skuCode": "307679", "stockQuantity": 2}, {"skuCode": "263860", "stockQuantity": 0}]}})
        send_batch(CLIENT, [{"sku": "307679", "quantity": 2}, {"sku": "263860", "quantity": 0}], call=call)
        query, variables = call.calls[0]
        self.assertIn("updateProductVariants(inputs: $inputs)", query)
        self.assertEqual(
            variables,
            {
                "inputs": [
                    {"by": {"skuCode": "307679"}, "input": {"stockQuantity": 2}},
                    {"by": {"skuCode": "263860"}, "input": {"stockQuantity": 0}},
                ]
            },
        )

    def test_send_batch_refuses_more_than_twenty(self) -> None:
        with self.assertRaises(SystemExit):
            send_batch(CLIENT, items(21), call=FakeCall())

    def test_send_batch_refuses_out_of_range(self) -> None:
        for quantity in (-1, 10000):
            with self.assertRaises(SystemExit):
                send_batch(CLIENT, [{"sku": "307679", "quantity": quantity}], call=FakeCall())

    def test_send_batch_passes_rejection_through(self) -> None:
        call = FakeCall(ApiRejected("NOT_FOUND", "x"))
        with self.assertRaises(ApiRejected):
            send_batch(CLIENT, [{"sku": "999999", "quantity": 1}], call=call)

    def test_send_one_reads_back(self) -> None:
        call = FakeCall(
            {"updateProductVariant": {"productVariant": {"skuCode": "307679", "stockQuantity": 2}}},
            {"productVariant": {"skuCode": "307679", "stockQuantity": 2}},
        )
        send_one(CLIENT, {"sku": "307679", "quantity": 2}, call=call)
        update, readback = call.calls
        self.assertIn("updateProductVariant(by: $by, input: $input)", update[0])
        self.assertEqual(update[1], {"by": {"skuCode": "307679"}, "input": {"stockQuantity": 2}})
        self.assertIn("productVariant(by: $by)", readback[0])
        self.assertEqual(readback[1], {"by": {"skuCode": "307679"}})

    def test_send_one_mismatch_fails(self) -> None:
        call = FakeCall(
            {"updateProductVariant": {"productVariant": {"skuCode": "307679", "stockQuantity": 2}}},
            {"productVariant": {"skuCode": "307679", "stockQuantity": 5}},
        )
        with self.assertRaises(SystemExit):
            send_one(CLIENT, {"sku": "307679", "quantity": 2}, call=call)


if __name__ == "__main__":
    unittest.main()
