"""注残の警告一覧の画面（web/warnings.html）。ブラウザーは使わず、作りの約束だけを確かめる。"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "web" / "warnings.html"
NODE = shutil.which("node")


def page() -> str:
    return PAGE.read_text(encoding="utf-8")


def script() -> str:
    scripts = re.findall(r"<script>(.*?)</script>", page(), flags=re.S)
    assert len(scripts) == 1
    return scripts[0]


class WarningsPageTest(unittest.TestCase):
    def test_no_external_resources(self) -> None:
        # 卸在庫チェックの web.config の CSP（default-src 'self'）の中で動くこと。CDN を読まない
        self.assertNotRegex(page(), r"""(src|href)=["']https?://""")
        self.assertNotIn("<script src", page())

    def test_every_element_id_used_by_the_script_exists(self) -> None:
        ids = set(re.findall(r'\bid="([^"]+)"', page()))
        used = set(re.findall(r'el\("([^"]+)"\)', script()))
        self.assertEqual(used - ids, set())

    def test_api_is_relative_and_posts_send_the_header(self) -> None:
        # /api は同じサイトの下のアプリケーション。POST には X-Requested-With が要る（API が断る）
        self.assertIn('const API = "api";', script())
        self.assertIn('"X-Requested-With": "OrderWarnings"', script())

    def test_text_is_not_written_as_html(self) -> None:
        # 警告の内容・メモ・名前は画面に文字として出す（HTML として解釈させない）
        self.assertNotIn("innerHTML", script())
        self.assertNotIn("insertAdjacentHTML", script())

    def test_index_links_to_the_page(self) -> None:
        self.assertIn('<a href="warnings.html">注残の警告</a>', (ROOT / "web" / "index.html").read_text(encoding="utf-8"))

    @unittest.skipIf(NODE is None, "node がありません")
    def test_script_parses(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "warnings.js"
            path.write_text(script(), encoding="utf-8")
            done = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_malls_match_the_api(self) -> None:
        rules = (ROOT / "server" / "OrderWarnings.Api" / "MallRules.cs").read_text(encoding="utf-8")
        api_values = set(re.findall(r'public const string \w+ = "(\w+)";', rules))
        block = re.search(r"const MALLS = \{(.*?)\};", script(), flags=re.S).group(1)
        self.assertEqual(set(re.findall(r"(\w+): \"", block)), api_values)

    def test_columns_match_the_header(self) -> None:
        header = re.search(r"<thead>(.*?)</thead>\s*<tbody id=\"body\">", page(), flags=re.S).group(1)
        self.assertIn(f"const COLUMNS = {len(re.findall('<th[ >]', header))};", script())

    @unittest.skipIf(NODE is None, "node がありません")
    def test_group_by_order(self) -> None:
        function = re.search(r"^function groupByOrder.*?^}$", script(), flags=re.S | re.M).group(0)
        items = [
            {"id": 9, "orderRef": "B", "orderNo": "2", "lineNo": "10", "mall": "other"},
            {"id": 8, "orderRef": "-", "orderNo": "", "lineNo": "", "mall": "other"},
            {"id": 7, "orderRef": "A", "orderNo": "", "lineNo": "", "mall": "other"},
            {"id": 6, "orderRef": "", "orderNo": "", "lineNo": "", "mall": "other"},
            {"id": 5, "orderRef": "B", "orderNo": "2", "lineNo": "2", "mall": "other"},
            {"id": 4, "orderRef": "A", "orderNo": "1", "lineNo": "1", "mall": "other"},
        ]
        code = function + f"\nconsole.log(JSON.stringify(groupByOrder({json.dumps(items)})))"
        done = subprocess.run([NODE, "-e", code], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        groups = json.loads(done.stdout)
        # 注文は新しい順、明細は番号の順（10 は 2 の後）、注文番号が無い行は 1 行ずつ
        self.assertEqual([g["orderRef"] for g in groups], ["B", "", "A", ""])
        self.assertEqual([[w["id"] for w in g["items"]] for g in groups], [[5, 9], [8], [4, 7], [6]])
        self.assertEqual([g["orderNos"] for g in groups], [["2"], [], ["1"], []])

    @unittest.skipIf(NODE is None, "node がありません")
    def test_group_by_supplier(self) -> None:
        functions = "\n".join(
            re.search(rf"^function {name}.*?^}}$", script(), flags=re.S | re.M).group(0) for name in ("groupByOrder", "groupBySupplier")
        )
        base = {"orderNo": "1", "lineNo": "1", "mall": "other"}
        items = [
            {**base, "id": 1, "orderRef": "A", "webcd": "111", "supplierCd": None, "shortage": None},
            {**base, "id": 2, "orderRef": "A", "webcd": "111", "supplierCd": "5", "supplierName": "い商事", "cutoff": "12時", "shortage": 2},
            {**base, "id": 3, "orderRef": "B", "webcd": "111", "supplierCd": "5", "supplierName": "い商事", "cutoff": "12時", "shortage": 3},
            {**base, "id": 4, "orderRef": "B", "webcd": "222", "supplierCd": "5", "supplierName": "い商事", "cutoff": "12時", "shortage": 1},
            {**base, "id": 5, "orderRef": "C", "webcd": "333", "supplierCd": "9", "supplierName": "あ商事", "cutoff": None, "shortage": 1},
        ]
        code = functions + f"\nconsole.log(JSON.stringify(groupBySupplier({json.dumps(items)})))"
        done = subprocess.run([NODE, "-e", code], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        groups = json.loads(done.stdout)
        self.assertEqual([(g["name"], g["cutoff"], g["orders"]) for g in groups], [("あ商事", "", 1), ("い商事", "12時", 2), ("", "", 1)])
        self.assertEqual([(t["webcd"], t["shortage"]) for t in groups[1]["totals"]], [("111", 5), ("222", 1)])
        self.assertEqual(groups[2]["totals"], [{"webcd": "111", "shortage": 0, "unknown": 1}])


if __name__ == "__main__":
    unittest.main()
