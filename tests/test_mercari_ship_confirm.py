"""メルカリ出荷通知の本体。偽の基幹・メルカリを渡し、一時フォルダで動かす。外部には接続しない。"""
from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from mercari_ship_confirm import SENT_COLUMNS, run  # noqa: E402
from mercari_shops import ApiRejected  # noqa: E402
from ship_rules import JST  # noqa: E402

NOW = datetime(2026, 12, 10, 13, 0, tzinfo=JST)
ORDER_A = "2Jaah869JsAPmvQinBCTZJ"
ORDER_B = "2JaVPMqKeNrS2HZbwNZzLz"


def row(id=1, order_no=501, code=ORDER_A, **overrides) -> dict:
    base = {
        "id": id,
        "order_no": order_no,
        "customer_no": "order_" + (code or ORDER_B)[:10],
        "tw230_code": code,
        "carrier_cd": 3,
        "carrier_name": "ﾔﾏﾄ運輸",
        "tracking": "3604-1234-4454",
        "ship_date": date(2026, 12, 9),
        "updated": datetime(2026, 12, 9, 17, 0),
        "kubun": 120,
        "supplier_cd": None,
    }
    base.update(overrides)
    return base


def mercari_order(order_id=ORDER_A, status="WAITING_FOR_SHIPPING", unshipped=1) -> dict:
    return {"id": order_id, "status": status,
            "products": [{"productId": "P1", "variantId": "V1", "skuCode": "351433", "unshipped": unshipped, "method": "UNDECIDED"}]}


class FakeMercari:
    """メルカリの偽物。呼ばれた順を calls に残す。fail に (段階, 注文番号) → 例外 を入れると、その呼び出しで投げる。"""

    def __init__(self, orders=None, waiting=(), shippings=None):
        self.orders = dict(orders or {})
        self.waiting = list(waiting)
        self.shippings = dict(shippings or {})  # 注文番号 → [{"id", "status"}]
        self.calls = []
        self.fail = {}
        self.count = 0

    def _maybe_fail(self, step, order_id):
        error = self.fail.get((step, order_id))
        if error is not None:
            raise error

    def get_order(self, order_id):
        self.calls.append(("get", order_id))
        return self.orders.get(order_id)

    def list_waiting(self):
        self.calls.append(("waiting",))
        return self.waiting

    def list_shippings(self, order_id):
        self.calls.append(("shippings", order_id))
        return self.shippings.get(order_id, [])

    def create(self, key, order_id, products):
        self.calls.append(("create", key, order_id, tuple(p["quantity"] for p in products)))
        self._maybe_fail("create", order_id)
        self.count += 1
        shipping_id = f"S{self.count}"
        self.shippings.setdefault(order_id, []).append({"id": shipping_id, "status": "CREATED"})
        return shipping_id

    def set_tracking(self, order_id, shipping_id, code):
        self.calls.append(("tracking", order_id, shipping_id, code))
        self._maybe_fail("tracking", order_id)

    def complete(self, order_id, shipping_id):
        self.calls.append(("complete", order_id, shipping_id))
        self._maybe_fail("complete", order_id)
        for s in self.shippings.get(order_id, []):
            if s["id"] == shipping_id:
                s["status"] = "COMPLETED"


def go(folder, rows, mercari, *, dry_run=False, order=None, planned=None):
    return run(
        Path(folder), now=NOW, dry_run=dry_run, order=order,
        fetch_rows=lambda since: rows,
        fetch_planned=lambda order_nos: planned or {no: {("warehouse", 120)} for no in order_nos},
        get_order=mercari.get_order, list_waiting=mercari.list_waiting, list_shippings=mercari.list_shippings,
        create=mercari.create, set_tracking=mercari.set_tracking, complete=mercari.complete,
    )


def records(folder) -> list[dict]:
    path = Path(folder) / "sent.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def steps(mercari) -> list[str]:
    return [c[0] for c in mercari.calls]


class SendTest(unittest.TestCase):
    def test_sends_one_slip_in_three_steps(self):
        m = FakeMercari({ORDER_A: mercari_order(unshipped=2)})
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row()], m)
            saved = records(folder)
            audit = list(Path(folder).glob("ship_audit_*.csv"))
            header = (Path(folder) / "sent.csv").read_text(encoding="utf-8-sig").splitlines()[0]
        self.assertEqual(result.status, "sent")
        self.assertEqual(len(result.sent), 1)
        self.assertEqual(steps(m), ["get", "create", "tracking", "complete"])
        self.assertEqual(m.calls[1], ("create", "pandora-t940-1", ORDER_A, (2,)))
        self.assertEqual(m.calls[2], ("tracking", ORDER_A, "S1", "360412344454"))
        self.assertEqual([r["状態"] for r in saved], ["荷物を作った", "送れた"])
        self.assertEqual(saved[1]["荷物ID"], "S1")
        self.assertEqual(saved[1]["商品"], "351433:2")
        self.assertEqual(header.split(","), SENT_COLUMNS)
        self.assertEqual(len(audit), 1)

    def test_second_run_sends_nothing(self):
        m = FakeMercari({ORDER_A: mercari_order()})
        with tempfile.TemporaryDirectory() as folder:
            go(folder, [row()], m)
            m.calls.clear()
            result = go(folder, [row()], m)
        self.assertEqual(m.calls, [])
        self.assertEqual(result.to_send, 0)

    def test_second_box_is_recorded_without_sending(self):
        m = FakeMercari({ORDER_A: mercari_order()})
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row(id=1), row(id=2)], m)
            states = {r["T940_ID"]: r["状態"] for r in records(folder)}
            m.calls.clear()
            later = go(folder, [row(id=1), row(id=2), row(id=3)], m)  # 後の回に入力された 3 箱目
            last = records(folder)[-1]
        self.assertEqual(len(result.sent), 1)
        self.assertEqual(states["2"], "2箱目以降")
        self.assertEqual(later.to_send, 0)
        self.assertEqual((last["T940_ID"], last["状態"]), ("3", "2箱目以降"))
        self.assertNotIn("create", steps(m))

    def test_cancelled_and_shipped_orders_are_recorded(self):
        m = FakeMercari({ORDER_A: mercari_order(status="CANCELED"), ORDER_B: mercari_order(ORDER_B, status="COMPLETED")})
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row(id=1), row(id=2, order_no=502, code=ORDER_B)], m)
            states = [r["状態"] for r in records(folder)]
        self.assertEqual(states, ["キャンセル", "メルカリ側で発送済み"])
        self.assertEqual([d.state for d in result.notices], ["キャンセル"])
        self.assertNotIn("create", steps(m))

    def test_unsendable_slips_are_not_sent_or_recorded(self):
        m = FakeMercari({ORDER_A: mercari_order()})
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row(ship_date=None), row(id=2, tracking="ABC")], m)
            saved = records(folder)
        self.assertEqual(len(result.unsendable), 2)
        self.assertEqual(saved, [])
        self.assertEqual(m.calls, [])


class FindOrderTest(unittest.TestCase):
    def test_waiting_list_is_read_only_when_tw230_is_missing(self):
        m = FakeMercari({ORDER_A: mercari_order()})
        with tempfile.TemporaryDirectory() as folder:
            go(folder, [row()], m)
        self.assertNotIn("waiting", steps(m))

    def test_prefix_match(self):
        m = FakeMercari({ORDER_B: mercari_order(ORDER_B)}, waiting=[ORDER_A, ORDER_B])
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row(code=None, customer_no="order_" + ORDER_B[:10])], m)
        self.assertEqual(steps(m)[:2], ["waiting", "get"])
        self.assertEqual(result.sent[0].order_id, ORDER_B)

    def test_unknown_order_is_notified(self):
        m = FakeMercari(waiting=[ORDER_A])
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row(code="", customer_no="order_ZZZZZZZZZZ")], m)
            saved = records(folder)
        self.assertEqual(len(result.notices), 1)
        self.assertIn("特定できない", result.notices[0].reason)
        self.assertEqual(saved, [])

    def test_mixed_order_is_not_sent(self):
        m = FakeMercari({ORDER_A: mercari_order()})
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row()], m, planned={501: {("warehouse", 120), ("direct", 9)}})
        self.assertEqual(result.notices[0].reason, "自社倉庫と直送が混在する注文")
        self.assertNotIn("get", steps(m))


class ResumeTest(unittest.TestCase):
    def test_stopped_after_create_resumes_from_record(self):
        m = FakeMercari({ORDER_A: mercari_order()})
        m.fail[("tracking", ORDER_A)] = SystemExit("メルカリが一時的なエラーを返し続けたため止めました")
        with tempfile.TemporaryDirectory() as folder:
            first = go(folder, [row()], m)
            m.fail.clear()
            m.orders[ORDER_A] = mercari_order(unshipped=0)  # 荷物を作ったので未発送は 0
            m.calls.clear()
            second = go(folder, [row()], m)
            saved = records(folder)
        self.assertEqual(first.status, "failed")
        self.assertEqual(second.status, "sent")
        self.assertEqual(steps(m), ["get", "tracking", "complete"])  # 荷物は作り直さない
        self.assertEqual([r["状態"] for r in saved], ["荷物を作った", "送れた"])
        self.assertEqual(saved[-1]["商品"], "351433:1")  # 作ったときの商品を引き継ぐ
        self.assertEqual(m.count, 1)

    def test_lost_create_response_resumes_from_single_created_shipping(self):
        m = FakeMercari({ORDER_A: mercari_order(unshipped=0)}, shippings={ORDER_A: [{"id": "S7", "status": "CREATED"}]})
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row()], m)
        self.assertEqual(steps(m), ["get", "shippings", "tracking", "complete"])
        self.assertEqual(m.calls[2][2], "S7")
        self.assertEqual(len(result.sent), 1)

    def test_rejected_but_actually_completed(self):
        m = FakeMercari({ORDER_A: mercari_order()})

        def complete_then_fail(order_id, shipping_id):
            FakeMercari.complete(m, order_id, shipping_id)
            raise ApiRejected("FAILED_PRECONDITION", "failed precondition")

        m.complete = complete_then_fail
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row()], m)
            saved = records(folder)
        self.assertEqual(len(result.sent), 1)
        self.assertEqual(result.errors, [])
        self.assertEqual(saved[-1]["状態"], "送れた")


class ErrorTest(unittest.TestCase):
    def test_rejected_slip_is_error_and_next_continues(self):
        m = FakeMercari({ORDER_A: mercari_order(), ORDER_B: mercari_order(ORDER_B)})
        m.fail[("create", ORDER_A)] = ApiRejected("FAILED_PRECONDITION", "failed precondition")
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row(id=1), row(id=2, order_no=502, code=ORDER_B)], m)
            states = [(r["T940_ID"], r["状態"]) for r in records(folder)]
        self.assertEqual(result.status, "sent")
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(len(result.sent), 1)
        self.assertIn(("1", "エラー"), states)
        self.assertIn(("2", "送れた"), states)

    def test_error_slip_waits_until_updated_and_resumes_with_shipping(self):
        m = FakeMercari({ORDER_A: mercari_order()})
        m.fail[("tracking", ORDER_A)] = ApiRejected("BAD_USER_INPUT", "bad")
        with tempfile.TemporaryDirectory() as folder:
            go(folder, [row()], m)
            m.fail.clear()
            m.calls.clear()
            go(folder, [row()], m)
            self.assertEqual(m.calls, [])  # 基幹で直すまで送らない
            m.orders[ORDER_A] = mercari_order(unshipped=0)
            go(folder, [row(updated=datetime(2026, 12, 10, 9, 0))], m)
            saved = records(folder)
        self.assertEqual(steps(m), ["get", "tracking", "complete"])
        self.assertEqual(saved[-1]["状態"], "送れた")
        self.assertEqual(m.count, 1)

    def test_too_many_errors_stop(self):
        orders = {f"O{i:02d}": mercari_order(f"O{i:02d}") for i in range(25)}
        m = FakeMercari(orders)
        for order_id in orders:
            m.fail[("create", order_id)] = ApiRejected("FAILED_PRECONDITION", "x")
        rows = [row(id=i + 1, order_no=600 + i, code=f"O{i:02d}") for i in range(25)]
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, rows, m)
        self.assertEqual(result.status, "failed")
        self.assertEqual(len(result.errors), 21)
        self.assertIn("20 件を超えた", result.reason)

    def test_auth_failure_stops(self):
        m = FakeMercari({ORDER_A: mercari_order(), ORDER_B: mercari_order(ORDER_B)})
        m.fail[("create", ORDER_A)] = SystemExit("メルカリの認証に失敗しました（HTTP 401）")
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row(id=1), row(id=2, order_no=502, code=ORDER_B)], m)
        self.assertEqual(result.status, "failed")
        self.assertIn("認証", result.reason)
        creates = [c[2] for c in m.calls if c[0] == "create"]
        self.assertEqual(creates, [ORDER_A])  # 止めたので、次の注文は送らない

    def test_read_failure_is_failed(self):
        m = FakeMercari()

        def broken(order_id):
            raise SystemExit("メルカリが一時的なエラーを返し続けたため止めました")

        m.get_order = broken
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row()], m)
        self.assertEqual(result.status, "failed")


class OptionTest(unittest.TestCase):
    def test_dry_run_reads_but_does_not_send_or_record(self):
        m = FakeMercari({ORDER_A: mercari_order()})
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row()], m, dry_run=True)
            saved = records(folder)
            audit = list(Path(folder).glob("ship_audit_*.csv"))
        self.assertEqual(steps(m), ["get"])
        self.assertEqual(len(result.planned), 1)
        self.assertEqual(saved, [])
        self.assertEqual(len(audit), 1)

    def test_order_option_limits_to_one_order(self):
        m = FakeMercari({ORDER_A: mercari_order(), ORDER_B: mercari_order(ORDER_B)})
        with tempfile.TemporaryDirectory() as folder:
            result = go(folder, [row(id=1), row(id=2, order_no=502, code=ORDER_B)], m, order="502")
        self.assertEqual([d.order_id for d in result.sent], [ORDER_B])

    def test_changed_after_sending_is_notified_once(self):
        m = FakeMercari({ORDER_A: mercari_order()})
        with tempfile.TemporaryDirectory() as folder:
            go(folder, [row()], m)
            m.calls.clear()
            changed = go(folder, [row(tracking="999988887777")], m)
            again = go(folder, [row(tracking="999988887777")], m)
            last = records(folder)[-1]
        self.assertEqual(len(changed.changed), 1)
        self.assertEqual(again.changed, [])
        self.assertEqual(m.calls, [])
        self.assertEqual((last["状態"], last["送り状番号"], last["メルカリ注文番号"]), ("送った後に変更", "999988887777", ORDER_A))


if __name__ == "__main__":
    unittest.main()
