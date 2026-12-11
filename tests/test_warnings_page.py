"""注残の警告一覧の画面（web/warnings.html）。ブラウザーは使わず、作りの約束だけを確かめる。"""
from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
