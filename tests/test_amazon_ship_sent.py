"""Amazon 出荷通知の送り済みの記録。一時フォルダで読み書きする。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from ship_rules import (  # noqa: E402
    STATE_AMAZON_SHIPPED,
    STATE_CANCELLED,
    STATE_ERROR,
    STATE_SECOND_BOX,
    STATE_SENT,
)
from ship_sent import (  # noqa: E402
    SENT_COLUMNS,
    STATE_CHANGED,
    append_record,
    load_records,
    make_record,
    select_targets,
    sent_orders,
    sent_sources,
)

SENT_AT = datetime(2026, 11, 25, 13, 0, 5)


def row(**overrides) -> dict:
    base = {
        "id": 100,
        "order_no": 555,
        "remark": "a-250-7969256-0795831",
        "carrier_cd": 2,
        "carrier_name": "佐川急便",
        "tracking": "3604-1234-4454",
        "ship_date": date(2026, 11, 25),
        "updated": datetime(2026, 11, 25, 12, 30, 0, 123000),
        "kubun": 120,
        "supplier_cd": None,
    }
    base.update(overrides)
    return base


def record(state=STATE_SENT, source=("warehouse", 120), reason="", **row_overrides) -> dict:
    return make_record(
        row(**row_overrides),
        "250-7969256-0795831",
        state=state,
        carrier_code="Sagawa",
        ship_date="2026-11-25T03:30:00Z",
        items=[{"orderItemId": "A", "quantity": 2}, {"orderItemId": "B", "quantity": 1}],
        source=source,
        reason=reason,
        sent_at=SENT_AT,
    )


class FileTest(unittest.TestCase):
    def test_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(load_records(Path(folder) / "sent.csv"), [])

    def test_append_and_load_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ship_confirm" / "sent.csv"
            append_record(path, record())
            append_record(path, record(state=STATE_ERROR, id=101, reason="400 InvalidInput"))
            records = load_records(path)
            header = path.read_text(encoding="utf-8-sig").splitlines()[0]
        self.assertEqual(header.split(","), SENT_COLUMNS)
        self.assertEqual(len(records), 2)
        first = records[0]
        self.assertEqual(first["T940_ID"], "100")
        self.assertEqual(first["送り状番号"], "360412344454")
        self.assertEqual(first["明細"], "A:2;B:1")
        self.assertEqual(first["出荷元"], "warehouse:120")
        self.assertEqual(first["更新時間"], "2026-11-25 12:30:00.123000")
        self.assertEqual(first["送った日時"], "2026-11-25 13:00:05")
        self.assertEqual(records[1]["理由"], "400 InvalidInput")


class OtherColumnsTest(unittest.TestCase):
    """メルカリ出荷通知が、自分の列と終わった状態を渡して使う。"""

    def test_append_with_given_columns(self):
        columns = ["T940_ID", "メルカリ注文番号", "荷物ID", "状態"]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sent.csv"
            append_record(path, {"T940_ID": "7", "メルカリ注文番号": "2Jaah869Js", "荷物ID": "S1", "状態": "荷物を作った", "余り": "x"}, columns)
            header = path.read_text(encoding="utf-8-sig").splitlines()[0]
            records = load_records(path)
        self.assertEqual(header.split(","), columns)
        self.assertEqual(records[0]["荷物ID"], "S1")
        self.assertNotIn("余り", records[0])

    def test_finished_states_can_be_given(self):
        rows = [row(id=1), row(id=2), row(id=3)]
        records = [{"T940_ID": "1", "状態": "メルカリ側で発送済み"}, {"T940_ID": "2", "状態": "荷物を作った"},
                   {"T940_ID": "3", "状態": STATE_CANCELLED}]
        selection = select_targets(rows, records, finished=frozenset({"メルカリ側で発送済み", STATE_CANCELLED}))
        self.assertEqual([r["id"] for r in selection.targets], [2])


class SelectTargetsTest(unittest.TestCase):
    def test_new_rows_are_targets(self):
        selection = select_targets([row(id=1), row(id=2)], [])
        self.assertEqual([r["id"] for r in selection.targets], [1, 2])
        self.assertEqual(selection.changed, [])

    def test_finished_states_are_excluded(self):
        for state in (STATE_SENT, STATE_AMAZON_SHIPPED, STATE_CANCELLED, STATE_SECOND_BOX):
            with self.subTest(state=state):
                selection = select_targets([row()], [record(state=state)])
                self.assertEqual(selection.targets, [])
                self.assertEqual(selection.changed, [])

    def test_error_waits_until_updated(self):
        records = [record(state=STATE_ERROR)]
        self.assertEqual(select_targets([row()], records).targets, [])
        newer = row(updated=datetime(2026, 11, 25, 16, 0))
        self.assertEqual(select_targets([newer], records).targets, [newer])

    def test_latest_record_wins(self):
        # エラーのあと、更新されて送れた
        records = [record(state=STATE_ERROR), record(state=STATE_SENT, updated=datetime(2026, 11, 25, 16, 0))]
        self.assertEqual(select_targets([row(updated=datetime(2026, 11, 25, 16, 0))], records).targets, [])

    def test_changed_after_sending(self):
        for changed in (row(tracking="3604-1234-9999"), row(carrier_cd=3)):
            with self.subTest(changed=changed):
                selection = select_targets([changed], [record()])
                self.assertEqual(selection.targets, [])
                self.assertEqual([r["id"] for r, _ in selection.changed], [100])

    def test_same_values_with_other_format_is_not_changed(self):
        selection = select_targets([row(tracking=" 360412344454 ")], [record()])
        self.assertEqual(selection.changed, [])

    def test_changed_is_reported_once(self):
        changed = row(tracking="3604-1234-9999")
        records = [record(), record(state=STATE_CHANGED, tracking="3604-1234-9999")]
        self.assertEqual(select_targets([changed], records).changed, [])
        again = row(tracking="3604-1234-0000")
        self.assertEqual(len(select_targets([again], records).changed), 1)


class SentLookupTest(unittest.TestCase):
    def test_sent_orders_and_sources(self):
        records = [
            record(),
            record(state=STATE_ERROR, id=101, remark="a-111-1111111-1111111"),
            record(state=STATE_CHANGED),
            record(id=102, source=("direct", 5001)),
        ]
        records[1]["Amazon注文番号"] = "111-1111111-1111111"
        self.assertEqual(sent_orders(records), {"250-7969256-0795831"})
        self.assertEqual(sent_sources(records), {"250-7969256-0795831": {("warehouse", 120), ("direct", 5001)}})

    def test_amazon_shipped_is_not_sent_by_us(self):
        self.assertEqual(sent_orders([record(state=STATE_AMAZON_SHIPPED)]), set())


if __name__ == "__main__":
    unittest.main()
