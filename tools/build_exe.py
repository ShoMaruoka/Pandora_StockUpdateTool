"""ジョブを1つの exe にする。開発 PC で実行する。

    py -3 tools/build_exe.py                        dist/nightly_amazon.exe（夜間在庫更新）
    py -3 tools/build_exe.py amazon_ship_confirm    dist/amazon_ship_confirm.exe（Amazon 出荷通知）
    py -3 tools/build_exe.py logiless_mall_import   dist/logiless_mall_import.exe（注残取込 ロジレス_mall）
    py -3 tools/build_exe.py wholesale_alert        dist/wholesale_alert.exe（卸在庫・緊急発注チェック）
    py -3 tools/build_exe.py logiless_token_check   dist/logiless_token_check.exe（ロジレスのトークンの期限監視）
    py -3 tools/build_exe.py cart_watch             dist/cart_watch.exe（カート喪失・利益判定の深夜の取得）
    py -3 tools/build_exe.py nightly_mercari        dist/nightly_mercari.exe（メルカリ在庫更新）
    py -3 tools/build_exe.py mercari_ship_confirm   dist/mercari_ship_confirm.exe（メルカリ出荷通知）
    py -3 tools/build_exe.py rakuten_order_update   dist/rakuten_order_update.exe（楽天・Yahoo 注文更新）

ビルドの前にテストを流し、失敗したら exe は作らない。
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE_DIR = ROOT / "全モール在庫更新ツール（EC_Inventory_App_v05_FIX）"
# 関数の中で読み込むモジュール。exe に確実に入れる。
HIDDEN = (
    "amazon_listings",
    "amazon_report",
    "amazon_ship_pattern",  # API にだけある SKU の配送パターンを読む（No.48）
    "business_day",
    "item_master",
    "logiless_api",
    "logiless_stock",
    "notify_chatwork",
    "quote_stock",
    "wholesale_stock",
    "pyodbc",
    "jpholiday",
)
# Amazon 出荷通知で、関数の中で読み込むモジュール。
SHIP_HIDDEN = (
    "amazon_listings",
    "amazon_orders",
    "engine",
    "notify_chatwork",
    "ship_notify",
    "ship_rules",
    "ship_sent",
    "ship_source",
    "wholesale_stock",
    "pyodbc",
)
# 注残取込（ロジレス_mall）で、関数の中で読み込むモジュール。
MALL_HIDDEN = (
    "amazon_listings",
    "amazon_ship_pattern",  # Amazon の配送パターンでメール便を決める
    "logiless_api",
    "logiless_orders",
    "logiless_order_csv",
    "logiless_tw230",
    "nekopos_warehouse",  # ネコポスの引当倉庫の警告
    "order_warning_checks",  # 警告一覧の仕入先・入荷予定
    "order_warnings_store",  # 注残の警告一覧に残す
    "notify_chatwork",
    "ship_rules",
    "ship_source",
    "wholesale_stock",
    "business_day",  # 休業日の取込結果をためる判定
    "jpholiday",
    "pyodbc",
)
# 卸在庫・緊急発注チェックで、関数の中で読み込むモジュール。
ALERT_HIDDEN = (
    "alert_stock",
    "amazon_listings",
    "amazon_report",
    "amazon_sales",
    "business_day",
    "jpholiday",
    "notify_chatwork",
    "wholesale_stock",
    "pyodbc",
    # 第 2 次開発: カート喪失・利益判定（_cart）と 7／14／30 日の販売比較（_sales）。どちらも関数の中で読み込む
    "cart_judge",
    "cart_cost",
    "cart_profit",
    "cart_rules",
    "cart_store",
    "sales_summary",
)
# カート喪失・利益判定の深夜の取得で、関数の中で読み込むモジュール（ログは wholesale_alert の仕組みを使う）。
CART_HIDDEN = (
    "amazon_listings",
    "amazon_report",
    "notify_chatwork",
    "wholesale_alert",
)
# ロジレスのトークンの期限監視で、関数の中で読み込むモジュール。
TOKEN_HIDDEN = ("notify_chatwork",)
# メルカリ在庫更新で、関数の中で読み込むモジュール（在庫の取得は夜間在庫更新と同じ）。
MERCARI_HIDDEN = (
    "business_day",
    "item_master",
    "logiless_api",
    "logiless_stock",
    "mercari_products",
    "mercari_shops",
    "notify_chatwork",
    "quote_stock",
    "wholesale_stock",
    "jpholiday",
    "pyodbc",
)
# メルカリ出荷通知で、関数の中で読み込むモジュール。
MERCARI_SHIP_HIDDEN = (
    "mercari_orders",
    "mercari_ship_notify",
    "mercari_ship_source",
    "mercari_shops",
    "notify_chatwork",
    "ship_notify",
    "ship_source",
    "wholesale_stock",
    "pyodbc",
)
# 楽天・Yahoo 注文更新で、関数の中で読み込むモジュール。
RAKUTEN_ORDER_HIDDEN = (
    "amazon_ship_confirm",
    "business_day",
    "notify_chatwork",
    "rakuten_order_notify",
    "rakuten_rms",
    "rakuten_rules",
    "rakuten_source",
    "rakuten_stores",
    "rms_memo_queue",
    "order_warnings_store",
    "ship_notify",
    "ship_sent",
    "wholesale_stock",
    "yahoo_orders",
    "jpholiday",
    "pyodbc",
)
TARGETS = {
    "nightly_amazon": {"script": "nightly_amazon.py", "hidden": HIDDEN},
    "amazon_ship_confirm": {"script": "amazon_ship_confirm.py", "hidden": SHIP_HIDDEN},
    "logiless_mall_import": {"script": "logiless_mall_import.py", "hidden": MALL_HIDDEN},
    "wholesale_alert": {"script": "wholesale_alert.py", "hidden": ALERT_HIDDEN},
    "logiless_token_check": {"script": "logiless_token_check.py", "hidden": TOKEN_HIDDEN},
    "cart_watch": {"script": "cart_watch.py", "hidden": CART_HIDDEN},
    "nightly_mercari": {"script": "nightly_mercari.py", "hidden": MERCARI_HIDDEN},
    "mercari_ship_confirm": {"script": "mercari_ship_confirm.py", "hidden": MERCARI_SHIP_HIDDEN},
    "rakuten_order_update": {"script": "rakuten_order_update.py", "hidden": RAKUTEN_ORDER_HIDDEN},
}
DEFAULT = "nightly_amazon"
REQUIRED = ("PyInstaller", "openpyxl", "pyodbc", "jpholiday", "cryptography")


def pyinstaller_command(name: str) -> list[str]:
    target = TARGETS[name]
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--console",
        "--name",
        name,
        "--paths",
        str(ROOT / "tools"),
        "--paths",
        str(ENGINE_DIR),
        "--distpath",
        str(ROOT / "dist"),
        "--workpath",
        str(ROOT / "build"),
        "--specpath",
        str(ROOT / "build"),
    ]
    for module in target["hidden"]:
        command += ["--hidden-import", module]
    command.append(str(ROOT / "tools" / target["script"]))
    return command


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    name = args[0] if args else DEFAULT
    if name not in TARGETS:
        print(f"作れる exe: {', '.join(TARGETS)}")
        return 1
    missing = [package for package in REQUIRED if importlib.util.find_spec(package) is None]
    if missing:
        print("足りないパッケージ: " + ", ".join(missing))
        print("py -3 -m pip install pyinstaller openpyxl pyodbc jpholiday")
        return 1
    tests = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=ROOT)
    if tests.returncode != 0:
        print("テストが失敗したため、exe は作りません。")
        return 1
    command = pyinstaller_command(name)
    built = subprocess.run(command, cwd=ROOT)
    if built.returncode != 0:
        print("exe の作成に失敗しました。")
        return 1
    print(f"作成しました: {ROOT / 'dist' / (name + '.exe')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
