"""exe に入れるものの一覧。ビルドは動かさない。"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_exe  # noqa: E402


class BuildExeTest(unittest.TestCase):
    def test_holiday_library_and_business_day_are_bundled(self) -> None:
        # jpholiday は business_day の関数の中で読み込むので、確実に入れる。
        self.assertIn("jpholiday", build_exe.HIDDEN)
        self.assertIn("business_day", build_exe.HIDDEN)

    def test_logiless_common_module_is_bundled(self) -> None:
        # logiless_stock は関数の中で読み込まれ、その中で logiless_api を使う。
        self.assertIn("logiless_api", build_exe.HIDDEN)
        self.assertIn("logiless_stock", build_exe.HIDDEN)

    def test_holiday_library_is_required_to_build(self) -> None:
        self.assertIn("jpholiday", build_exe.REQUIRED)

    def test_bundled_names_can_be_imported(self) -> None:
        import importlib.util

        for name in build_exe.HIDDEN:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))


class TargetsTest(unittest.TestCase):
    def test_default_is_nightly_amazon(self) -> None:
        command = build_exe.pyinstaller_command(build_exe.DEFAULT)
        self.assertEqual(build_exe.DEFAULT, "nightly_amazon")
        self.assertEqual(command[command.index("--name") + 1], "nightly_amazon")
        self.assertTrue(command[-1].endswith("nightly_amazon.py"))
        for module in build_exe.HIDDEN:
            self.assertIn(module, command)

    def test_ship_confirm_exe(self) -> None:
        command = build_exe.pyinstaller_command("amazon_ship_confirm")
        self.assertEqual(command[command.index("--name") + 1], "amazon_ship_confirm")
        self.assertTrue(command[-1].endswith("amazon_ship_confirm.py"))
        hidden = {command[i + 1] for i, part in enumerate(command) if part == "--hidden-import"}
        # 関数の中で読み込むモジュール
        for module in ("engine", "ship_source", "ship_notify", "notify_chatwork", "wholesale_stock", "amazon_orders", "pyodbc"):
            self.assertIn(module, hidden)

    def test_ship_modules_can_be_imported(self) -> None:
        import importlib.util

        sys.path.insert(0, str(ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"))
        for name in build_exe.TARGETS["amazon_ship_confirm"]["hidden"]:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))

    def test_logiless_mall_import_exe(self) -> None:
        command = build_exe.pyinstaller_command("logiless_mall_import")
        self.assertTrue(command[-1].endswith("logiless_mall_import.py"))
        hidden = {command[i + 1] for i, part in enumerate(command) if part == "--hidden-import"}
        for module in ("logiless_api", "logiless_orders", "logiless_order_csv", "logiless_tw230", "ship_source", "notify_chatwork", "business_day", "jpholiday", "amazon_ship_pattern", "amazon_listings", "nekopos_warehouse", "order_warnings_store", "pyodbc"):
            self.assertIn(module, hidden)
        for name in build_exe.MALL_HIDDEN:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))

    def test_wholesale_alert_exe(self) -> None:
        import importlib.util

        command = build_exe.pyinstaller_command("wholesale_alert")
        self.assertTrue(command[-1].endswith("wholesale_alert.py"))
        hidden = {command[i + 1] for i, part in enumerate(command) if part == "--hidden-import"}
        for module in ("alert_stock", "amazon_sales", "amazon_listings", "amazon_report", "business_day", "notify_chatwork", "wholesale_stock", "pyodbc"):
            self.assertIn(module, hidden)
        for name in build_exe.ALERT_HIDDEN:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))

    def test_morning_exe_has_cart_and_sales(self) -> None:  # 関数の中で読み込むので、指定が無いと exe で必ず失敗する
        for name in ("cart_judge", "cart_cost", "cart_profit", "cart_rules", "cart_store", "sales_summary"):
            with self.subTest(name=name):
                self.assertIn(name, build_exe.ALERT_HIDDEN)

    def test_cart_watch_exe(self) -> None:
        import importlib.util

        command = build_exe.pyinstaller_command("cart_watch")
        self.assertTrue(command[-1].endswith("cart_watch.py"))
        hidden = {command[i + 1] for i, part in enumerate(command) if part == "--hidden-import"}
        for module in ("amazon_listings", "amazon_report", "notify_chatwork", "wholesale_alert"):
            self.assertIn(module, hidden)
        for name in build_exe.CART_HIDDEN:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))

    def test_logiless_token_check_exe(self) -> None:
        import importlib.util

        command = build_exe.pyinstaller_command("logiless_token_check")
        self.assertTrue(command[-1].endswith("logiless_token_check.py"))
        hidden = {command[i + 1] for i, part in enumerate(command) if part == "--hidden-import"}
        self.assertIn("notify_chatwork", hidden)  # main の中で読み込む
        for name in build_exe.TOKEN_HIDDEN:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))

    def test_nightly_mercari_exe(self) -> None:
        import importlib.util

        command = build_exe.pyinstaller_command("nightly_mercari")
        self.assertTrue(command[-1].endswith("nightly_mercari.py"))
        hidden = {command[i + 1] for i, part in enumerate(command) if part == "--hidden-import"}
        for module in ("mercari_shops", "mercari_products", "wholesale_stock", "logiless_stock", "quote_stock", "item_master", "business_day", "notify_chatwork", "jpholiday", "pyodbc"):
            self.assertIn(module, hidden)
        for name in build_exe.MERCARI_HIDDEN:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))

    def test_mercari_ship_confirm_exe(self) -> None:
        import importlib.util

        command = build_exe.pyinstaller_command("mercari_ship_confirm")
        self.assertTrue(command[-1].endswith("mercari_ship_confirm.py"))
        hidden = {command[i + 1] for i, part in enumerate(command) if part == "--hidden-import"}
        for module in ("mercari_orders", "mercari_ship_source", "mercari_ship_notify", "mercari_shops", "ship_source", "notify_chatwork", "pyodbc"):
            self.assertIn(module, hidden)
        for name in build_exe.MERCARI_SHIP_HIDDEN:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))

    def test_rakuten_order_update_exe(self) -> None:
        import importlib.util

        command = build_exe.pyinstaller_command("rakuten_order_update")
        self.assertTrue(command[-1].endswith("rakuten_order_update.py"))
        hidden = {command[i + 1] for i, part in enumerate(command) if part == "--hidden-import"}
        for module in ("rakuten_rms", "rakuten_source", "yahoo_orders", "rakuten_order_notify", "business_day",
                       "amazon_ship_confirm", "ship_sent", "notify_chatwork", "pyodbc", "rms_memo_queue",
                       "order_warnings_store"):
            self.assertIn(module, hidden)
        for name in build_exe.RAKUTEN_ORDER_HIDDEN:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))

    def test_unknown_name_is_refused(self) -> None:
        self.assertEqual(build_exe.main(["unknown_tool"]), 1)


if __name__ == "__main__":
    unittest.main()
