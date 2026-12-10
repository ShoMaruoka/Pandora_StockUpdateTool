"""卸在庫チェックの Amazon の販売。SP-API の注文レポートを作って読み、自社出荷の注文明細にする。Amazon へは書き込まない。

使うのは GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL。購入者の氏名・住所・電話を含まないので、
制限付きデータのトークンが要らない。読む列は下の COLUMNS だけで、レポートの本文はファイルに残さない。
仕様: docs/卸在庫チェック_仕様.md「Amazon の販売実績」
"""
from __future__ import annotations

import csv
import gzip
import io
import time
from datetime import date, datetime, timedelta
from urllib.request import urlopen

from alert_files import CANCELLED, JST, InputError, japan_date
from alert_rules import nf

REPORT_TYPE = "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_ORDER_DATE_GENERAL"
MAX_DAYS = 30  # 1 回のレポートで頼む日数の上限
POLL_SECONDS = 30
POLL_LIMIT = 40  # 最長 20 分待つ
MERCHANT = "Merchant"
# 読む列。ここに無い列（市区町村・郵便番号など）は読まない。
COLUMNS = ("amazon-order-id", "purchase-date", "order-status", "fulfillment-channel", "sku", "product-name", "item-status", "quantity")


class ReportError(RuntimeError):
    """レポートを作れない、時間切れ、列が足りないとき。空の販売として続けない。"""


def windows(start: str, end: str, max_days: int = MAX_DAYS) -> list[tuple[str, str]]:
    """集計期間を、max_days 日以内の区切りにする（日付は JST、両端を含む）。"""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last:
        raise ValueError(f"期間が逆です: {start}〜{end}")
    out = []
    while first <= last:
        stop = min(last, first + timedelta(days=max_days - 1))
        out.append((first.isoformat(), stop.isoformat()))
        first = stop + timedelta(days=1)
    return out


def request_body(start: str, end: str, marketplace_id: str) -> dict:
    """JST の start 0:00 から end の翌日 0:00 の直前まで。"""
    begin = datetime.fromisoformat(start).replace(tzinfo=JST)
    finish = datetime.fromisoformat(end).replace(tzinfo=JST) + timedelta(days=1) - timedelta(seconds=1)
    return {
        "reportType": REPORT_TYPE,
        "marketplaceIds": [marketplace_id],
        "dataStartTime": begin.isoformat(),
        "dataEndTime": finish.isoformat(),
    }


def parse_orders(text: str, start: str, end: str) -> dict:
    """レポート本文を、自社出荷・キャンセル以外・期間内の注文明細にする。

    返り値の rows は alert_rules.calculate にそのまま渡せる {sku, name, date, q}。
    同じ注文・同じ SKU の 2 行目以降は除く（ファイル入力で同じ明細IDを除くのと同じ扱い）。
    """
    reader = csv.reader(io.StringIO(text), delimiter="\t")
    head = [nf(x).lower() for x in next(reader, [])]
    missing = [key for key in COLUMNS if key not in head]
    if missing:
        raise ReportError("注文レポートに列がありません: " + ", ".join(missing))
    index = {key: head.index(key) for key in COLUMNS}
    rows, seen = [], set()
    counts = {"lines": 0, "other_channel": 0, "cancelled": 0, "outside": 0, "duplicate": 0}
    for values in reader:
        if not any(values):
            continue
        counts["lines"] += 1

        def cell(key: str) -> str:
            pos = index[key]
            return nf(values[pos]) if pos < len(values) else ""

        sku = cell("sku")
        if not sku:
            continue
        if cell("fulfillment-channel") != MERCHANT:
            counts["other_channel"] += 1
            continue
        if CANCELLED.search(cell("order-status") + " " + cell("item-status")):
            counts["cancelled"] += 1
            continue
        try:
            day = japan_date(cell("purchase-date"))
        except InputError as exc:
            raise ReportError(str(exc)) from exc
        if not start <= day <= end:
            counts["outside"] += 1
            continue
        quantity = cell("quantity")
        if not quantity.isdigit():
            raise ReportError("注文レポートの数量が不正です: " + sku)
        if int(quantity) == 0:  # 数量 0 の明細は販売に数えない
            counts["cancelled"] += 1
            continue
        key = (cell("amazon-order-id"), sku)
        if key in seen:
            counts["duplicate"] += 1
            continue
        seen.add(key)
        rows.append({"sku": sku, "name": cell("product-name"), "date": day, "q": int(quantity)})
    return {"rows": rows, "counts": counts}


def fetch_orders(start: str, end: str, *, poll_seconds: int = POLL_SECONDS, sleep=time.sleep) -> dict:
    """期間の注文をレポートで取る。失敗は ReportError か SystemExit（認証・HTTP）で止まる。"""
    import amazon_listings as al

    store = al._load_store()
    al._access_token(store)
    rows: list[dict] = []
    counts: dict[str, int] = {}
    for first, last in windows(start, end):
        text = _report_text(store, request_body(first, last, al.MARKETPLACE_ID), poll_seconds, sleep)
        part = parse_orders(text, first, last)
        rows.extend(part["rows"])
        for key, value in part["counts"].items():
            counts[key] = counts.get(key, 0) + value
    return {"rows": rows, "counts": counts}


def _report_text(store: dict, body: dict, poll_seconds: int, sleep) -> str:
    import amazon_listings as al
    from amazon_report import decode_report

    created = al._sp_json(store, "POST", "/reports/2021-06-30/reports", body)
    report_id = str(created.get("reportId") or "")
    if not report_id:
        raise ReportError("注文レポートの ID が応答にありません")
    for _ in range(POLL_LIMIT):
        sleep(poll_seconds)
        status = al._sp_get(store, f"/reports/2021-06-30/reports/{report_id}")
        state = str(status.get("processingStatus") or "")
        if state == "DONE":
            document_id = str(status.get("reportDocumentId") or "")
            break
        if state in ("CANCELLED", "FATAL"):
            # CANCELLED は「期間にデータが無い」ときにも返る。注文が 1 件も無い日は実際には無いので、失敗として扱う。
            raise ReportError(f"注文レポートを作れませんでした（{state}）")
    else:
        raise ReportError("注文レポートの作成が時間内に終わりませんでした")
    document = al._sp_get(store, f"/reports/2021-06-30/documents/{document_id}")
    # 署名付きURLなので、アクセストークンは付けない。本文はメモリだけで扱い、ファイルに書かない。
    with urlopen(str(document["url"]), timeout=120) as response:
        raw = response.read()
    if document.get("compressionAlgorithm") == "GZIP":
        raw = gzip.decompress(raw)
    return decode_report(raw)
