"""ロジレスの受注（API）を、画面から落とす受注明細 CSV（SalesOrderLine-*.csv）の形にする。

取込側（CsvBatchProcessor の ロジレス_mall プロファイル）が使う列は、2026-12-02 に手で落とした CSV と
同じ受注を API で引いて突き合わせ、値が一致することを確かめた。使わない列は空にする。
- 70 列・列名と並びは手で落とした CSV と同じ。1 行目は列名
- 文字コードは CP932（バッチ設定 batch_config_logiless_mall の inputEncoding が Sjis）、改行 CRLF、全項目ダブルクォート
- 1 明細 1 行。セット商品は親明細と子明細が別の行になる（取込側が 子明細 != 1 で子を除く）
"""
from __future__ import annotations

import csv
import io
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

COLUMNS = [
    "受注コード", "親受注コード", "伝票日付", "転記日付", "伝票ステータス", "配送ステータス", "入金ステータス", "承認ステータス",
    "顧客コード", "購入者名1", "購入者名2", "購入者名かな1", "購入者名かな2", "購入者 国", "購入者 郵便番号", "購入者 都道府県",
    "購入者 住所1", "購入者 住所2", "購入者 住所3", "購入者 電話番号", "購入者 FAX番号", "購入者 メールアドレス",
    "お届け先名1", "お届け先名2", "お届け先名かな1", "お届け先名かな2", "お届け先 国", "お届け先 郵便番号", "お届け先 都道府県",
    "お届け先 住所1", "お届け先 住所2", "お届け先 住所3", "お届け先 電話番号", "お届け先 FAX番号", "お届け先 メールアドレス",
    "合計金額", "商品合計", "ポイント利用", "クーポン利用", "値引き", "送料", "その他手数料", "税合計", "支払方法", "配送方法",
    "配送温度", "お届け希望日", "お届け希望時間帯", "送り状番号", "購入者による備考", "マーチャントによる備考", "納品書 特記事項",
    "出荷通知", "受注日時", "入金日時", "完了日時", "受注明細コード", "受注明細ステータス", "商品コード", "商品名", "明細行備考欄",
    "販売単価", "税区分", "税率", "数量", "小計", "引当待ち数量", "引当済み数量", "親明細", "子明細",
]

# API の delivery_method（コード）→ 画面 CSV の「配送方法」（名称）。SO9610 は名称に「ネコポス」を含むかを見る。
DELIVERY_METHODS = {
    "sagawa": "佐川急便 飛脚宅配便",
    "yamato_nekoposu": "ヤマト運輸 ネコポス",
}
# 出荷待ち・キャンセルは、住所待ちで保留した受注を読み直したときに出る（ふだんの取得は入金待ち・引当待ちだけ）
DOCUMENT_STATUS_NAMES = {
    "WaitingForPayment": "入金待ち",
    "WaitingForAllocation": "引当待ち",
    "WaitingForShipment": "出荷待ち",
    "Shipped": "出荷済み",
    "Cancel": "キャンセル",
}
DELIVERY_STATUS_NAMES = {
    "WaitingForShipment": "出荷待ち",
    "Working": "出荷作業中",
    "PartlyShipped": "一部出荷済み",
    "Shipped": "出荷済み",
    "Pending": "保留",
    "Cancel": "キャンセル",
}
LINE_STATUS_NAMES = {
    "WaitingForAllocation": "引当待ち",
    "WaitingForTransfer": "入荷待ち",
    "Allocated": "引当済み",
    "Shipped": "出荷済み",
    "Cancel": "キャンセル",
}
# CP932 に無いが、よく似た CP932 の文字がある文字。
CP932_SUBSTITUTES = str.maketrans({"〜": "～", "−": "－", "‖": "∥", "¢": "￠", "£": "￡", "¬": "￢", "—": "―"})
SHIP_CUTOFF = time(14, 0)  # 営業日のこの時刻より前の注文はその日に出荷する（着日指定が無い受注の着日の計算）
ENCODING = "cp932"
TEMP_PREFIX = "temp_"  # 取込側の excludePattern（temp_*）に当たるので、書きかけを拾われない


class OrderSkipped(ValueError):
    """この受注だけ CSV にしない（他の受注は続ける）。"""


def default_arrival_date(ordered_at: datetime, closed) -> date:
    """着日指定が無い受注の着日（2026-12-08 担当者の要望）。closed(day) は休業日（土日・祝日・会社休業日）なら True。
    営業日の SHIP_CUTOFF より前の注文はその日に出荷、それ以降（ちょうども含む）と休業日の注文は次の営業日に出荷する。
    着日は出荷日の翌日（土曜・祝日でもよい）。基準はモールの注文日時。"""
    ship = ordered_at.date()
    if ordered_at.time() >= SHIP_CUTOFF or closed(ship):
        ship += timedelta(days=1)
        for _ in range(60):  # 年末年始などの連休でも抜けられる日数
            if not closed(ship):
                break
            ship += timedelta(days=1)
    return ship + timedelta(days=1)


def _arrival_text(ordered_at, closed, now: datetime | None) -> str:
    """注文日時が読めなければ空（SO9610 が実行日の翌日にする）。
    住所待ちで何日か保留した受注は、注文日時からだと着日が今日以前になる。そのときは取り込む時点から数える。"""
    if closed is None:
        return ""
    try:
        when = datetime.strptime(_text(ordered_at).strip()[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""
    arrival = default_arrival_date(when, closed)
    if now is not None and arrival <= now.date():
        arrival = default_arrival_date(now, closed)
    return arrival.strftime("%Y-%m-%d")


def order_rows(order: dict, closed=None, now: datetime | None = None) -> list[dict]:
    """closed(day) を渡すと、着日指定が無い受注に default_arrival_date の着日を入れる（渡さなければ空のまま）。
    now（取り込む時刻）を渡すと、着日が今日以前になる受注は now から数え直す。"""
    code = str(order.get("code") or "").strip()
    method = DELIVERY_METHODS.get(str(order.get("delivery_method") or ""))
    if method is None:
        raise OrderSkipped(f"{code}: 配送方法の対応表に無いコードです（{order.get('delivery_method')}）")
    delivery = _delivery(order, code)
    lines = order.get("lines") or []
    if not lines:
        raise OrderSkipped(f"{code}: 明細がありません")
    head = {
        "受注コード": code,
        "伝票日付": _date(order.get("document_date")),
        "転記日付": _date(order.get("posting_date")),
        "伝票ステータス": _name(DOCUMENT_STATUS_NAMES, order.get("document_status")),
        "配送ステータス": _name(DELIVERY_STATUS_NAMES, order.get("delivery_status")),
        "購入者名1": _text(order.get("buyer_name1")),
        "購入者名2": _text(order.get("buyer_name2")),
        "購入者名かな1": _text(order.get("buyer_name_kana1")),
        "購入者名かな2": _text(order.get("buyer_name_kana2")),
        "お届け先名1": _text(order.get("recipient_name1")),
        "お届け先名2": _text(order.get("recipient_name2")),
        "お届け先名かな1": _text(order.get("recipient_name_kana1")),
        "お届け先名かな2": _text(order.get("recipient_name_kana2")),
        "お届け先 国": _text(order.get("recipient_country")),
        "お届け先 郵便番号": _text(order.get("recipient_post_code")),
        "お届け先 都道府県": _text(order.get("recipient_prefecture")),
        "お届け先 住所1": _text(order.get("recipient_address1")),
        "お届け先 住所2": _text(order.get("recipient_address2")),
        "お届け先 住所3": _text(delivery.get("recipient_address3")),
        "お届け先 電話番号": _text(order.get("recipient_phone")),
        "配送方法": method,
        "お届け希望日": _text(delivery.get("delivery_preferred_date")).strip() or _arrival_text(order.get("ordered_at"), closed, now),
        "お届け希望時間帯": _text(delivery.get("delivery_preferred_time_zone")),
        "購入者による備考": _text(order.get("buyer_comment")),
        "受注日時": _text(order.get("ordered_at")),
    }
    rows = []
    for line in lines:
        article_code = _text(line.get("article_code")).strip()
        if not article_code:
            raise OrderSkipped(f"{code}: 商品コードが空の明細があります")
        row = {column: "" for column in COLUMNS}
        row.update(head)
        row.update(
            {
                "受注明細コード": _text(line.get("code")),
                "受注明細ステータス": _name(LINE_STATUS_NAMES, line.get("status")),
                "商品コード": article_code,
                "商品名": _text(line.get("article_name")),
                "販売単価": _number(line.get("price")),
                "数量": _number(line.get("quantity")),
                "小計": _number(line.get("subtotal")),
                "親明細": _flag(line.get("is_parent")),
                "子明細": _flag(line.get("is_child")),
            }
        )
        rows.append(row)
    return rows


def build_rows(orders: list[dict], closed=None, now: datetime | None = None) -> tuple[list[dict], list[str]]:
    """全受注の行と、CSV にしなかった受注の理由。closed・now は order_rows と同じ。"""
    rows: list[dict] = []
    skipped: list[str] = []
    for order in orders:
        try:
            rows.extend(order_rows(order, closed, now))
        except OrderSkipped as exc:
            skipped.append(str(exc))
    return rows, skipped


def encode_csv(rows: list[dict]) -> tuple[bytes, int]:
    """CP932 の CSV。CP932 に無い文字は ? にして、その文字数を返す。"""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    replaced = 0
    for row in rows:
        values = []
        for column in COLUMNS:
            value, count = to_cp932(row.get(column, ""))
            replaced += count
            values.append(value)
        writer.writerow(values)
    return buffer.getvalue().encode(ENCODING), replaced


def to_cp932(text: str) -> tuple[str, int]:
    text = str(text).translate(CP932_SUBSTITUTES)
    try:
        text.encode(ENCODING)
        return text, 0
    except UnicodeEncodeError:
        pass
    chars, count = [], 0
    for char in text:
        try:
            char.encode(ENCODING)
            chars.append(char)
        except UnicodeEncodeError:
            chars.append("?")
            count += 1
    return "".join(chars), count


def write_atomic(folder: Path, name: str, payload: bytes) -> Path:
    """temp_ 付きで書いてから名前を変える。取込側に書きかけのファイルを拾わせない。"""
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / name
    temp = folder / (TEMP_PREFIX + name)
    with open(temp, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, final)
    return final


def _delivery(order: dict, code: str) -> dict:
    """お届け希望日・時間帯・住所3 は出荷単位（outbound_deliveries）にある。複数で食い違えば扱わない。"""
    deliveries = order.get("outbound_deliveries") or []
    if not deliveries:
        return {}
    keys = ("recipient_address3", "delivery_preferred_date", "delivery_preferred_time_zone")
    first = {key: deliveries[0].get(key) for key in keys}
    for other in deliveries[1:]:
        if {key: other.get(key) for key in keys} != first:
            raise OrderSkipped(f"{code}: 出荷が複数あり、お届け希望日・時間帯・住所3 が食い違っています")
    return first


def _text(value) -> str:
    return "" if value is None else str(value)


def _date(value) -> str:
    return _text(value)[:10]


def _name(names: dict, value) -> str:
    return names.get(str(value or ""), _text(value))


def _number(value) -> str:
    if value is None or value == "":
        return ""
    number = float(value)
    return str(int(number)) if number.is_integer() else str(value)


def _flag(value) -> str:
    return "1" if str(value or "0").strip() in ("1", "true", "True") else "0"
