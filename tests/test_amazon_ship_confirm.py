"""Amazon 出荷通知の本体の流れ。基幹と Amazon は偽物を渡す。"""
from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))

from amazon_orders import OrdersError, ShipmentResult  # noqa: E402
from amazon_ship_confirm import AUDIT_NAME, EXIT, run  # noqa: E402
from ship_rules import JST, REASON_NO_SHIP_DATE, BaseLine  # noqa: E402
from ship_sent import STATE_CHANGED, load_records  # noqa: E402

NOW = datetime(2026, 11, 25, 15, 0, tzinfo=JST)
WAREHOUSES = {120, 150, 400}


def t940(t940_id, amazon_id, order_no=None, **overrides) -> dict:
    base = {
        "id": t940_id,
        "order_no": order_no if order_no is not None else 9000 + t940_id,
        "remark": f"a-{amazon_id}",
        "carrier_cd": 2,
        "carrier_name": "佐川急便",
        "tracking": f"3604-0000-{t940_id:04d}",
        "ship_date": datetime(2026, 11, 25),
        "updated": datetime(2026, 11, 25, 14, 30),
        "kubun": 120,
        "supplier_cd": None,
    }
    base.update(overrides)
    return base


def amazon(order_id, status="UNSHIPPED", items=(("A", 1, 0, 1),)):
    return {
        "orderId": order_id,
        "createdTime": "2026-11-24T08:57:41.054Z",
        "fulfillment": {"fulfillmentStatus": status},
        "orderItems": [
            {"orderItemId": i, "quantityOrdered": o, "product": {"sellerSku": sku},
             "fulfillment": {"quantityFulfilled": f, "quantityUnfulfilled": u}}
            for (i, o, f, u), sku in zip(items, ("540849", "123456", "654321"))
        ],
    }


A1 = "250-0000000-0000001"
A2 = "250-0000000-0000002"
A3 = "250-0000000-0000003"


class Fake:
    def __init__(self, rows, orders, responses=None, planned=None, lines=None, audit_dir=None):
        self.rows = rows
        self.orders = orders
        self.responses = dict(responses or {})
        self.planned = planned or {}
        self.lines = lines or {}
        self.audit_dir = audit_dir
        self.got = []
        self.confirmed = []
        self.audit_seen_before_send = []
        self.since = None

    def fetch_rows(self, since):
        self.since = since
        return [dict(r) for r in self.rows]

    def fetch_planned(self, order_nos):
        return {o: self.planned.get(o, {("warehouse", 120)}) for o in order_nos}

    def fetch_lines(self, order_no):
        return self.lines[order_no]

    def fetch_existing(self, ids):
        current = {r["id"] for r in self.rows}
        return {i for i in ids if i in current}

    def get_order(self, order_id):
        self.got.append(order_id)
        value = self.orders.get(order_id)
        if isinstance(value, Exception):
            raise value
        return value

    def confirm(self, order_id, body):
        if self.audit_dir is not None:
            self.audit_seen_before_send.append(any(self.audit_dir.glob(AUDIT_NAME.format(stamp="*"))))
        self.confirmed.append((order_id, body))
        status = self.responses.get(body["packageDetail"]["packageReferenceId"], 204)
        return ShipmentResult(status, "" if status == 204 else f"error {status}")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def go(self, fake, **kwargs):
        fake.audit_dir = self.out
        return run(
            self.out,
            now=NOW,
            dry_run=kwargs.pop("dry_run", False),
            order=kwargs.pop("order", None),
            warehouse_codes=WAREHOUSES,
            fetch_rows=fake.fetch_rows,
            fetch_planned=fake.fetch_planned,
            fetch_lines=fake.fetch_lines,
            fetch_existing=fake.fetch_existing,
            get_order=fake.get_order,
            confirm=fake.confirm,
        )

    def records(self):
        return load_records(self.out / "sent.csv")

    def audit(self):
        files = sorted(self.out.glob(AUDIT_NAME.format(stamp="*")))
        self.assertEqual(len(files), 1)
        with files[0].open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))


class FlowTest(Base):
    def test_sends_and_records(self):
        fake = Fake([t940(1, A1), t940(2, A2)], {A1: amazon(A1), A2: amazon(A2)})
        result = self.go(fake)
        self.assertEqual(result.status, "sent")
        self.assertEqual(EXIT[result.status], 0)
        self.assertEqual([c[0] for c in fake.confirmed], [A1, A2])
        self.assertTrue(all(fake.audit_seen_before_send))
        self.assertEqual([(r["T940_ID"], r["状態"]) for r in self.records()], [("1", "送れた"), ("2", "送れた")])
        self.assertEqual(len(result.sent), 2)
        self.assertEqual(fake.since, datetime(2026, 11, 18, 15, 0))
        body = fake.confirmed[0][1]["packageDetail"]
        self.assertEqual(body["packageReferenceId"], "1")
        self.assertEqual(body["trackingNumber"], "360400000001")
        self.assertEqual(body["shipDate"], "2026-11-25T05:30:00Z")
        self.assertEqual(len(self.audit()), 2)

    def test_dry_run_sends_and_records_nothing(self):
        fake = Fake([t940(1, A1)], {A1: amazon(A1)})
        result = self.go(fake, dry_run=True)
        self.assertEqual(result.status, "sent")
        self.assertEqual(fake.confirmed, [])
        self.assertEqual(fake.got, [A1])
        self.assertFalse((self.out / "sent.csv").exists())
        rows = self.audit()
        self.assertEqual(rows[0]["扱い"], "送る")
        self.assertEqual(rows[0]["明細"], "A:1")
        self.assertEqual((rows[0]["carrierCode"], rows[0]["shippingMethod"]), ("Sagawa", "佐川急便"))

    def test_second_run_does_not_resend(self):
        fake = Fake([t940(1, A1)], {A1: amazon(A1)})
        self.go(fake)
        again = Fake([t940(1, A1)], {A1: amazon(A1)})
        result = run_again = self.go(again)
        self.assertEqual(again.confirmed, [])
        self.assertEqual(again.got, [])
        self.assertEqual(run_again.status, "sent")
        self.assertEqual(result.sent, [])

    def test_second_box_and_amazon_shipped_are_recorded(self):
        fake = Fake(
            [t940(1, A1), t940(2, A1), t940(3, A2)],
            {A1: amazon(A1), A2: amazon(A2, "SHIPPED", (("A", 1, 1, 0),))},
        )
        self.go(fake)
        self.assertEqual([c[1]["packageDetail"]["packageReferenceId"] for c in fake.confirmed], ["1"])
        states = {r["T940_ID"]: r["状態"] for r in self.records()}
        self.assertEqual(states, {"1": "送れた", "2": "2箱目以降", "3": "Amazon側で出荷済み"})

    def test_box_added_in_later_run(self):
        self.go(Fake([t940(1, A1)], {A1: amazon(A1)}))
        later = Fake([t940(1, A1), t940(2, A1)], {A1: amazon(A1, "SHIPPED", (("A", 1, 1, 0),))})
        self.go(later)
        self.assertEqual(later.confirmed, [])
        self.assertEqual(self.records()[-1]["状態"], "2箱目以降")

    def test_pending_is_not_recorded(self):
        fake = Fake([t940(1, A1)], {A1: amazon(A1, "PENDING")})
        self.go(fake)
        self.assertEqual(fake.confirmed, [])
        self.assertEqual(self.records(), [])

    def test_unsendable_rows_are_reported_not_sent(self):
        fake = Fake([t940(1, A1, ship_date=None), t940(2, "bad")], {})
        result = self.go(fake)
        self.assertEqual(fake.got, [])
        self.assertEqual(self.records(), [])
        self.assertEqual(sorted(j.t940_id for j in result.unsendable), [1, 2])
        self.assertIn(REASON_NO_SHIP_DATE, [j.reason for j in result.unsendable])

    def test_cancelled_and_not_found_are_reported(self):
        fake = Fake([t940(1, A1), t940(2, A2)], {A1: amazon(A1, "CANCELLED"), A2: None})
        result = self.go(fake)
        self.assertEqual(fake.confirmed, [])
        self.assertEqual(sorted(d.t940_id for d in result.notices), [1, 2])
        self.assertEqual([r["状態"] for r in self.records()], ["キャンセル"])

    def test_order_option_limits_to_one_order(self):
        fake = Fake([t940(1, A1), t940(2, A2)], {A1: amazon(A1), A2: amazon(A2)})
        self.go(fake, order=A2)
        self.assertEqual(fake.got, [A2])
        self.assertEqual([c[0] for c in fake.confirmed], [A2])

    def test_changed_after_sending_is_reported_once(self):
        self.go(Fake([t940(1, A1)], {A1: amazon(A1)}))
        changed = Fake([t940(1, A1, tracking="9999")], {A1: amazon(A1)})
        result = self.go(changed)
        self.assertEqual(changed.confirmed, [])
        self.assertEqual(len(result.changed), 1)
        self.assertEqual(self.records()[-1]["状態"], STATE_CHANGED)
        again = self.go(Fake([t940(1, A1, tracking="9999")], {A1: amazon(A1)}))
        self.assertEqual(again.changed, [])

    def test_reentered_box_with_new_tracking_is_reported_once(self):
        # 送った後、基幹で送り状を入れ直して（ID が変わる）送り状番号を直した
        self.go(Fake([t940(1, A1)], {A1: amazon(A1)}))
        reentered = Fake([t940(5, A1, order_no=9001, tracking="3604-9999-9999")], {A1: amazon(A1, "SHIPPED", (("A", 1, 1, 0),))})
        result = self.go(reentered)
        self.assertEqual(reentered.confirmed, [])
        self.assertEqual(reentered.got, [])
        self.assertEqual([(row["id"], record["T940_ID"]) for row, record in result.changed], [(5, "1")])
        self.assertEqual(self.records()[-1]["状態"], STATE_CHANGED)
        again = self.go(Fake([t940(5, A1, order_no=9001, tracking="3604-9999-9999")], {A1: amazon(A1)}))
        self.assertEqual(again.changed, [])

    def test_reentered_box_without_change_is_quiet(self):
        self.go(Fake([t940(1, A1)], {A1: amazon(A1)}))
        reentered = Fake([t940(5, A1, order_no=9001, tracking="3604-0000-0001")], {A1: amazon(A1, "SHIPPED", (("A", 1, 1, 0),))})
        result = self.go(reentered)
        self.assertEqual(result.changed, [])
        self.assertEqual(reentered.confirmed, [])
        self.assertEqual(self.records()[-1]["状態"], "2箱目以降")

    def test_real_second_box_is_not_reported(self):
        self.go(Fake([t940(1, A1)], {A1: amazon(A1)}))
        later = Fake([t940(1, A1), t940(2, A1)], {A1: amazon(A1, "SHIPPED", (("A", 1, 1, 0),))})
        result = self.go(later)
        self.assertEqual(result.changed, [])
        self.assertEqual(self.records()[-1]["状態"], "2箱目以降")

    def test_mixed_order_uses_source_lines(self):
        rows = [t940(1, A1, order_no=500), t940(2, A1, order_no=500, kubun=None, supplier_cd=5001)]
        order = amazon(A1, items=(("A", 2, 0, 2), ("B", 1, 0, 1)))
        fake = Fake(
            rows,
            {A1: order},
            planned={500: {("warehouse", 120), ("direct", 5001)}},
            lines={500: {("warehouse", 120): [BaseLine(1, "P1", "540849", 2)], ("direct", 5001): [BaseLine(2, "P2", "123456", 1)]}},
        )
        self.go(fake)
        items = {c[1]["packageDetail"]["packageReferenceId"]: c[1]["packageDetail"]["orderItems"] for c in fake.confirmed}
        self.assertEqual(items, {"1": [{"orderItemId": "A", "quantity": 2}], "2": [{"orderItemId": "B", "quantity": 1}]})
        self.assertEqual({r["出荷元"] for r in self.records()}, {"warehouse:120", "direct:5001"})

    def test_two_warehouses_are_not_split(self):
        rows = [t940(1, A1, order_no=500), t940(2, A1, order_no=500, kubun=150)]
        fake = Fake(rows, {A1: amazon(A1)}, planned={500: {("warehouse", 120), ("warehouse", 150)}})
        self.go(fake)
        self.assertEqual([c[1]["packageDetail"]["packageReferenceId"] for c in fake.confirmed], ["1"])


class StopTest(Base):
    def test_400_and_404_continue(self):
        fake = Fake([t940(1, A1), t940(2, A2), t940(3, A3)], {A1: amazon(A1), A2: amazon(A2), A3: amazon(A3)},
                    responses={"1": 400, "2": 404})
        result = self.go(fake)
        self.assertEqual(result.status, "sent")
        self.assertEqual(len(fake.confirmed), 3)
        states = {r["T940_ID"]: (r["状態"], r["理由"]) for r in self.records()}
        self.assertEqual(states["1"], ("エラー", "400 error 400"))
        self.assertEqual(states["3"], ("送れた", ""))
        self.assertEqual(len(result.errors), 2)

    def test_auth_server_and_network_errors_stop(self):
        for status in (401, 403, 429, 500, 503, 0):
            with self.subTest(status=status):
                self.tearDown()
                self.setUp()
                fake = Fake([t940(1, A1), t940(2, A2), t940(3, A3)], {A1: amazon(A1), A2: amazon(A2), A3: amazon(A3)},
                            responses={"2": status})
                result = self.go(fake)
                self.assertEqual(result.status, "failed")
                self.assertEqual(EXIT[result.status], 1)
                self.assertEqual(len(fake.confirmed), 2)  # 3件目は送らない
                self.assertEqual([r["状態"] for r in self.records()], ["送れた"])
                self.assertIn(str(status), result.reason)

    def test_too_many_errors_stop(self):
        rows = [t940(i, f"250-0000000-{i:07d}") for i in range(1, 26)]
        orders = {f"250-0000000-{i:07d}": amazon(f"250-0000000-{i:07d}") for i in range(1, 26)}
        fake = Fake(rows, orders, responses={str(i): 400 for i in range(1, 26)})
        result = self.go(fake)
        self.assertEqual(result.status, "failed")
        self.assertEqual(len(fake.confirmed), 21)

    def test_get_order_failure_stops_before_sending(self):
        fake = Fake([t940(1, A1), t940(2, A2)], {A1: amazon(A1), A2: OrdersError(403, "Unauthorized")})
        result = self.go(fake)
        self.assertEqual(result.status, "failed")
        self.assertEqual(fake.confirmed, [])
        self.assertIn("403", result.reason)

    def test_base_system_failure(self):
        fake = Fake([], {})

        def broken(since):
            raise SystemExit("販売管理に接続できません")

        fake.fetch_rows = broken
        result = self.go(fake)
        self.assertEqual(result.status, "failed")
        self.assertIn("販売管理", result.reason)


if __name__ == "__main__":
    unittest.main()
