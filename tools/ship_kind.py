"""在庫更新（Amazon・メルカリ）で使う配送の区分と、配送パターンの表。外部には接続しない。

仕様: docs/夜間在庫更新_仕様.md「配送パターン」、docs/メルカリ在庫更新_仕様.md「配送区分」（2026-12-21 No.48）。

区分は 3 つ:
- DIRECT（メーカー直送）: 送らない。Amazon・メルカリの今の数量のまま残す
- MAIL（倉庫（メール便））: 横浜・大阪第１・西日本の 3 倉庫の在庫を使う
- PARCEL（それ以外）: 従来の 5 倉庫の在庫を使う

注残取込・カート喪失が使う amazon_ship_pattern.pattern_kind（名前の末尾のメール便／宅配便）とは規則が違うので混ぜない。
上町出荷・T2K出荷のメール便は、ここでは PARCEL である（2026-12-21 丸岡さん）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from engine import parse_sku

DIRECT, MAIL, PARCEL = "direct", "mail", "parcel"
DIRECT_NAME = "メーカー直送（宅配便）"
MAIL_NAME = "倉庫（メール便）"
# 2026-12-21 の出品レポートにあった名前。これ以外の名前は PARCEL にし、知らない名前として知らせる。
KNOWN_NAMES = frozenset(
    {
        DIRECT_NAME,
        MAIL_NAME,
        "移行された配送パターン（倉庫-宅配便）",
        "上町出荷（宅配便）",
        "上町出荷（メール便）",
        "T2K出荷（宅配便）",
        "T2K出荷（メール便）",
    }
)
LABELS = {DIRECT: "メーカー直送", MAIL: "メール便", PARCEL: "宅配便"}
# 配送パターンの表がこれより古いときは使わない（年末年始の休みをまたげる長さ）。
MAX_TABLE_AGE = timedelta(days=7)
TABLE_NAME = "amazon_ship_groups.json"


def kind_of(name: str | None) -> str:
    """配送パターン名から区分。空と知らない名前は PARCEL。"""
    text = (name or "").strip()
    if text == DIRECT_NAME:
        return DIRECT
    if text == MAIL_NAME:
        return MAIL
    return PARCEL


def is_unknown(name: str | None) -> bool:
    """空ではなく、2026-12-21 の一覧に無い名前か。"""
    text = (name or "").strip()
    return bool(text) and text not in KNOWN_NAMES


def save_table(path: Path, groups: dict[str, str], now: datetime) -> None:
    """出品者SKU → 配送パターン名の表を書き直す。途中で止まっても壊れないよう、別名に書いてから置き換える。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"created_at": now.isoformat(timespec="seconds"), "groups": {str(k): str(v or "") for k, v in groups.items()}}
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(body, ensure_ascii=False, indent=0), encoding="utf-8")
    temp.replace(path)


def load_table(path: Path, now: datetime) -> dict:
    """表を読む。{"ok": bool, "groups": {...}, "created_at": datetime|None, "reason": str}。

    無い・読めない・7 日より古いときは ok=False で、reason に理由を入れる。
    """
    path = Path(path)
    if not path.exists():
        return _unusable("配送パターンの表がありません")
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        created = datetime.fromisoformat(str(body["created_at"]))
        groups = {str(k): str(v or "") for k, v in dict(body["groups"]).items()}
    except (OSError, ValueError, KeyError, TypeError):
        return _unusable("配送パターンの表を読めません")
    if now - created > MAX_TABLE_AGE:
        return {"ok": False, "groups": groups, "created_at": created, "reason": f"配送パターンの表が古すぎます（{created:%Y-%m-%d %H:%M} 作成）"}
    return {"ok": True, "groups": groups, "created_at": created, "reason": ""}


def _unusable(reason: str) -> dict:
    return {"ok": False, "groups": {}, "created_at": None, "reason": reason}


def webcd_kinds(groups: dict[str, str]) -> dict[str, set[str]]:
    """表の出品者SKU を WebCD にして、WebCD ごとの区分を集める。見積（7 桁）など WebCD にならない SKU は入れない。"""
    found: dict[str, set[str]] = {}
    for sku, name in groups.items():
        webcd = parse_sku(str(sku)).webcd
        if webcd:
            found.setdefault(str(webcd), set()).add(kind_of(name))
    return found


def mercari_kind(sku: str, groups: dict[str, str], by_webcd: dict[str, set[str]]) -> tuple[str, str]:
    """メルカリの商品管理コードの区分と、決めた理由。

    1. 同じ出品者SKU が表にあれば、その区分
    2. 無ければ同じ WebCD の Amazon の SKU。区分が 1 つならそれ、分かれたら宅配便
    3. どちらも無ければ宅配便
    """
    code = str(sku or "").strip()
    if code in groups:
        return kind_of(groups[code]), "同じ SKU"
    webcd = parse_sku(code).webcd
    kinds = by_webcd.get(str(webcd)) if webcd else None
    if not kinds:
        return PARCEL, "Amazon に無い"
    if len(kinds) == 1:
        return next(iter(kinds)), "同じ WebCD"
    return PARCEL, "WebCD で区分が分かれた"


def label(kind: str, why: str = "") -> str:
    """監査に書く区分の文字。例: 「メール便（同じ SKU）」。"""
    text = LABELS.get(kind, kind)
    return f"{text}（{why}）" if why else text
