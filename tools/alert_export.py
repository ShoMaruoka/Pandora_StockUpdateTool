"""卸在庫チェックの CSV。現行 HTML の「発注用 CSV」「詳細 CSV」「未照合・要確認 CSV」と同じ列・同じ書式にする。

UTF-8（BOM 付き）、カンマ区切り、CRLF、すべての値をダブルクォートで囲む。
= + - @ タブ CR で始まる文字列には ' を付ける（数式として開かれないように）。
"""
from __future__ import annotations

import re

from alert_rules import js_round, js_str

FORMULA_START = re.compile(r"^[=+\-@\t\r]")
FILTERS = ("all", "overall", "regional", "yoko", "osaka")
NOTE = "地域別需要は想定配分。自社在庫・入荷予定・発注ロット未考慮"


def to_csv(rows: list[list]) -> str:
    def field(value) -> str:
        text = js_str(value)
        if isinstance(value, str) and FORMULA_START.match(text):
            text = "'" + text
        return '"' + text.replace('"', '""') + '"'

    return "﻿" + "\r\n".join(",".join(field(v) for v in row) for row in rows)


def selected_alerts(result: dict, mode: str = "all") -> list[dict]:
    """HTML の selectedAlerts。画面のフィルターと CSV を同じ行にする。"""
    if mode not in FILTERS:
        raise ValueError(f"フィルターは {', '.join(FILTERS)} のどれか: {mode}")
    return [
        g
        for g in result["alerts"]
        if mode == "all"
        or (mode == "overall" and g["status"] in ("欠品", "緊急"))
        or (mode == "regional" and g["status"] == "倉庫別緊急")
        or (mode == "yoko" and bool(g["yokoCheck"]))
        or (mode == "osaka" and bool(g["osakaCheck"]))
    ]


def simple_rows(result: dict, days: int, target: int, mode: str = "all") -> tuple[str, list[list]]:
    head = [
        "判定", "WebCD", "商品名", "規格", "発注目安（全体確保上限・倉庫別緊急は参考値）", "発注・補充確認先",
        "横浜在庫", "大阪在庫", "八尾在庫", "八尾2在庫（対象商品のみ）", "西在庫（対象商品のみ）", "対象卸在庫",
        f"目標必要数（{target}日分）", "不足数", f"販売実数（{days}日）", "在庫日数", "確認理由",
    ]
    rows = [
        [
            g["status"], g["code"], g["name"], g["spec"], g["cap"], g["warehouseAction"], g["g"], g["osaka"], g["h"],
            g["i"] if g["special"] else "", g["j"] if g["special"] else "", g["stock"], g["needed"], g["short"],
            g["units"], js_round(g["coverage"]), g["reason"],
        ]
        for g in selected_alerts(result, mode)
    ]
    return "卸在庫_発注用_" + result["stockDate"].replace("-", "") + ".csv", [head, *rows]


def detail_rows(result: dict, days: int, target: int, mode: str = "all") -> tuple[str, list[list]]:
    head = [
        "判定", "WebCD", "商品CD", "商品名", "規格", "仕入先名", "販売SKU", "集計開始", "集計終了", "集計日数",
        "Amazon注文数量（販売単位）", "販売数量（卸単位換算）", "平均日販", "在庫横浜", "在庫八尾", "在庫八尾2", "在庫西",
        "対象倉庫", "卸在庫合計", "在庫日数", f"{target}日分必要数", "現時点確保可能上限", "卸在庫不足数",
        "直近3日平均日販", "前回在庫差", "卸在庫純減/日", "純減ペース推定在庫日数", "確認理由", "発注・補充確認先",
        "大阪在庫", "横浜想定在庫日数", "大阪想定在庫日数", "横浜想定販売配分（%）", "注意",
    ]
    rows = [
        [
            g["status"], g["code"], g["jan"], g["name"], g["spec"], g["supplier"], g["sku"], result["start"],
            result["end"], days, g["ordered"], g["units"], js_round(g["daily"]), g["g"], g["h"],
            g["i"] if g["special"] else "", g["j"] if g["special"] else "", "G+H+I+J" if g["special"] else "G+H",
            g["stock"], js_round(g["coverage"]), g["needed"], g["cap"], g["short"], js_round(g["shortDaily"]),
            "" if g["delta"] is None else g["delta"], js_round(g["decline"]), js_round(g["trendCoverage"]),
            g["reason"], g["warehouseAction"], g["osaka"], js_round(g["yokoDays"]), js_round(g["osakaDays"]),
            result["share"], NOTE,
        ]
        for g in selected_alerts(result, mode)
    ]
    return "卸在庫_緊急発注_" + result["end"].replace("-", "") + ".csv", [head, *rows]


def unknown_rows(result: dict) -> tuple[str, list[list]]:
    rows = [[u["sku"], u["name"], u["qty"], u["reason"]] for u in result["unknown"]]
    rows += [[g["sku"], g["name"], g["ordered"], "対象卸在庫の数値が空欄または不正"] for g in result["invalid"]]
    return "卸在庫_照合要確認_" + result["end"].replace("-", "") + ".csv", [["販売SKU", "商品名", "販売数量（販売単位）", "理由"], *rows]
