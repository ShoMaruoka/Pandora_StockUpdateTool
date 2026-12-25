"""警告一覧の仕入先・入荷予定の確認（No.57）。DB へは接続しない（カーソルは偽物）。"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import order_warning_checks as checks  # noqa: E402


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed: list[tuple] = []

    def execute(self, sql, *params):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows


def warning(category="引当", order_no="100", line_no="1") -> dict:
    return {"区分": category, "受注番号": order_no, "注文番号": "503-1", "明細番号": line_no, "WebCD": "9", "内容": "x"}


class SupplierTest(unittest.TestCase):
    def test_supplier_is_added_to_shortage_rows_only(self) -> None:
        cursor = FakeCursor([(100, 1, 5, "見本商事 ", " 12：00　翌営業日", 2), (100, 2, None, None, None, 1)])
        rows = [warning(), warning(line_no="2"), warning(line_no="9"), warning("廃盤", "200"), warning(order_no="")]
        result = checks.add_suppliers(cursor, rows)
        self.assertEqual(cursor.executed[0][1], (100,))  # 引当の受注だけを 1 回で読む
        self.assertEqual(
            {key: result[0][key] for key in ("仕入先CD", "仕入先名", "受付時間", "不足数")},
            {"仕入先CD": "5", "仕入先名": "見本商事", "受付時間": "12：00　翌営業日", "不足数": 2},
        )
        self.assertEqual((result[1]["仕入先CD"], result[1]["不足数"]), ("", 1))
        for row in result[2:]:
            self.assertNotIn("仕入先CD", row)
        self.assertNotIn("仕入先CD", rows[0])  # 元の行は変えない

    def test_nothing_is_read_without_shortage_rows(self) -> None:
        cursor = FakeCursor([])
        checks.add_suppliers(cursor, [warning("廃盤")])
        self.assertEqual(cursor.executed, [])

    def test_many_orders_are_read_in_chunks(self) -> None:
        cursor = FakeCursor([])
        checks.add_suppliers(cursor, [warning(order_no=str(i)) for i in range(1, checks.IN_CHUNK + 2)])
        self.assertEqual([len(params) for _, params in cursor.executed], [checks.IN_CHUNK, 1])


class IncomingTest(unittest.TestCase):
    def test_one_row_per_warehouse(self) -> None:
        cursor = FakeCursor([
            (100, 1, 120, "横浜倉庫", 111, 2, 5, "見本商事", "12時"),
            (100, 1, 400, None, None, 1, None, None, None),
        ])
        rows = checks.incoming(cursor, [{"受注番号": "100", "注文番号": "503-1", "明細数": "1"}])
        self.assertEqual(cursor.executed[0][1], (checks.INCOMING_KIND, 100))
        self.assertEqual(rows[0]["区分"], "入荷予定")
        self.assertEqual(rows[0]["注文番号"], "503-1")
        self.assertEqual(rows[0]["内容"], "入荷予定（発注残）に 2 個引き当たっています（横浜倉庫）。")
        self.assertEqual((rows[0]["仕入先名"], rows[0]["不足数"]), ("見本商事", 2))
        self.assertIn("倉庫CD 400", rows[1]["内容"])
        self.assertEqual(rows[1]["WebCD"], "")

    def test_nothing_without_successes(self) -> None:
        cursor = FakeCursor([])
        self.assertEqual(checks.incoming(cursor, []), [])
        self.assertEqual(cursor.executed, [])


class Kikan:
    """基幹の表の中身を渡すと、SQL の表の名前で答える偽のカーソル。"""

    def __init__(self, orders=(), deleted=(), lines=(), incoming=(), nekopos=(), tw230=(), t610_refs=()):
        self.tables = [
            ("H.倉庫CD NOT IN", nekopos), ("T616受注削除", [(n,) for n in deleted]), ("T611受注明細", lines),
            ("T820引当", incoming), ("TW230パンドラ連携", tw230), ("客先注文番号", t610_refs), ("T610受注", [(n,) for n in orders]),
        ]
        self.result = []

    def execute(self, sql, *params):
        rows = next(rows for name, rows in self.tables if name in sql)
        self.result = [row for row in rows if "客先注文番号" in sql or row[0] in params]

    def fetchall(self):
        return self.result


def open_row(category, order_no="100", line_no="1", order_ref="503-1111111-2222222") -> dict:
    return {"id": 1, "category": category, "order_no": order_no, "order_ref": order_ref, "line_no": line_no}


class ResolvedTest(unittest.TestCase):
    def reason(self, row, **tables) -> str | None:
        return checks.resolved(Kikan(**tables), [row], datetime(2026, 12, 22, 9, 0)).get(1)

    def test_shortage(self) -> None:
        row = open_row("引当")
        self.assertEqual(self.reason(row, orders=[100], lines=[(100, 1, 0), (100, 2, 3)]), "欠品が解消しました")  # 直送でも 0 になる
        self.assertIsNone(self.reason(row, orders=[100], lines=[(100, 1, 1)]))
        self.assertIsNone(self.reason(row, orders=[100], lines=[(100, 1, None)]))
        self.assertIsNone(self.reason(row, orders=[100], lines=[(100, 2, 0)]))  # 明細が見つからない

    def test_incoming(self) -> None:
        row = open_row("入荷予定")
        self.assertIn("入荷予定", self.reason(row, orders=[100], lines=[(100, 1, 0)], incoming=[(100, 2)]))
        self.assertIsNone(self.reason(row, orders=[100], lines=[(100, 1, 0)], incoming=[(100, 1)]))
        self.assertIsNone(self.reason(row, orders=[100], lines=[(100, 1, 1)]))

    def test_nekopos(self) -> None:
        row = open_row("ネコポス倉庫")
        off = (100, 3, 9, 150, "東日本配送センター", 1, 1)
        # 1 つ目の引数は運送便CD。偽のカーソルは受注番号で絞る
        self.assertIsNone(self.reason(row, orders=[100], nekopos=[off]))
        self.assertIn("引当が無くなりました", self.reason(row, orders=[100]))
        self.assertIsNone(self.reason(row))  # 受注が無いだけでは済みにしない

    def test_not_created(self) -> None:
        row = open_row("受注未作成", order_no="")
        self.assertIn("受注ができました", self.reason(row, tw230=[("503-1111111-2222222", 1, 0)]))
        self.assertIn("受注ができました", self.reason(row, t610_refs=[("a-2222222", None)]))  # 手で作った受注
        self.assertIsNone(self.reason(row, tw230=[("503-1111111-2222222", 0, 1)]))
        self.assertIsNone(self.reason(row))
        self.assertIsNone(self.reason(open_row("受注未作成", order_no="", order_ref="-")))
        # 「同じ注文番号で作成済み」の知らせは人が済みにする
        self.assertIsNone(self.reason(open_row("受注未作成"), orders=[100], tw230=[("503-1111111-2222222", 1, 0)]))

    def test_deleted_order_applies_to_every_category(self) -> None:
        for category in ("引当", "入荷予定", "ネコポス倉庫", "受注未作成", "廃盤", "住所1文字数超過", "送付先文字数超過", "依頼主追記なし", "出荷単位数"):
            self.assertEqual(self.reason(open_row(category), deleted=[100]), "受注が削除されました", category)
        self.assertIsNone(self.reason(open_row("廃盤"), orders=[100], deleted=[100]))  # 受注があれば削除と見ない
        self.assertIsNone(self.reason(open_row("引当")))  # 削除の記録が無い

    def test_other_categories_are_left_to_people(self) -> None:
        for category in ("廃盤", "住所1文字数超過", "送付先文字数超過", "依頼主追記なし", "出荷単位数", "一覧保存"):
            self.assertIsNone(self.reason(open_row(category), orders=[100], lines=[(100, 1, 0)]), category)


class SqlTest(unittest.TestCase):
    def test_only_select_and_no_personal_columns(self) -> None:
        for sql in (checks.SUPPLIER_SQL, checks.INCOMING_SQL, checks.ORDERS_SQL, checks.DELETED_SQL, checks.SHORTAGE_SQL, checks.INCOMING_LEFT_SQL):
            self.assertTrue(sql.strip().startswith("SELECT"))
            self.assertNotRegex(sql, r"INSERT|UPDATE|DELETE|送付先|住所|電話|依頼主")


if __name__ == "__main__":
    unittest.main()
