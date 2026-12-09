"""卸在庫チェックのファイル入力。定番在庫（.xls か CSV／TSV）と、手作業の Amazon 注文レポートを読む。

現行 HTML（docs/卸在庫_緊急発注チェックツール.html）の decodeText、parseDelimited、
parseXls、stockData、orderData と同じ結果にする。.xls は HTML と同じく自前で読む（パッケージを足さない）。
注文レポートは購入者の個人情報を含むが、読むのは日付・SKU・商品名・数量・ステータス・明細IDだけである。
"""
from __future__ import annotations

import math
import re
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alert_rules import nf, stock_item

JST = timezone(timedelta(hours=9))
STOCK_COLUMNS = ("商品CD", "WebCD", "商品名", "規格", "仕入先CD", "仕入先名", "在庫横浜", "在庫八尾", "在庫八尾2", "在庫西")
ORDER_REQUIRED = ("purchase-date", "sku", "product-name", "quantity-purchased")
CANCELLED = re.compile(r"cancel(l)?ed|キャンセル", re.IGNORECASE)
END_OF_CHAIN = 0xFFFFFFFA


class InputError(ValueError):
    """入力ファイルが想定と違う。文言は HTML と同じにしている。"""


def _assert(condition, message: str) -> None:
    if not condition:
        raise InputError(message)


# ---- 文字コードと区切り ----


def decode_text(raw: bytes) -> str:
    if raw[:2] == b"\xff\xfe":
        return raw[2:].decode("utf-16-le", errors="replace")
    if raw[:2] == b"\xfe\xff":
        return raw[2:].decode("utf-16-be", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp932", errors="replace")


def parse_delimited(text: str) -> list[list[str]]:
    """HTML の parseDelimited。1行目にタブがあればタブ区切り。値が空の行は捨てる。"""
    text = text.removeprefix("﻿")
    first = re.split(r"\r?\n", text, maxsplit=1)[0]
    sep = "\t" if "\t" in first else ","
    out: list[list[str]] = []
    row: list[str] = []
    value = ""
    quoted = False
    i = 0
    while i < len(text):
        c = text[i]
        if quoted:
            if c == '"':
                if i + 1 < len(text) and text[i + 1] == '"':
                    value += '"'
                    i += 1
                else:
                    quoted = False
            else:
                value += c
        elif c == '"' and value == "":
            quoted = True
        elif c == sep:
            row.append(value)
            value = ""
        elif c in "\r\n":
            if c == "\r" and i + 1 < len(text) and text[i + 1] == "\n":
                i += 1
            row.append(value)
            if any(x != "" for x in row):
                out.append(row)
            row = []
            value = ""
        else:
            value += c
        i += 1
    _assert(not quoted, "引用符が閉じていないデータです")
    if value != "" or row:
        row.append(value)
        out.append(row)
    return out


# ---- .xls（BIFF8） ----


def _u16(b: bytes, o: int) -> int:
    return struct.unpack_from("<H", b, o)[0]


def _u32(b: bytes, o: int) -> int:
    return struct.unpack_from("<I", b, o)[0]


def _f64(b: bytes, o: int) -> float:
    return struct.unpack_from("<d", b, o)[0]


def _extract_workbook(b: bytes) -> bytes:
    """OLE の中から Workbook ストリームを取り出す（HTML の extractWorkbook）。"""
    _assert(len(b) >= 512 and b[:8] == bytes([208, 207, 17, 224, 161, 177, 26, 225]), "旧形式Excel（.xls）ではありません")
    h = b[:512]
    ss, ms = 2 ** _u16(h, 30), 2 ** _u16(h, 32)
    limit = len(b) // ss - 1
    _assert(ss in (512, 4096) and ms == 64, "未対応のExcel格納形式です")

    def sec(i: int) -> bytes:
        _assert(0 <= i < limit, "Excelのセクタ情報が破損しています")
        return b[(i + 1) * ss:(i + 2) * ss]

    fat_ids = [n for n in (_u32(h, 76 + i * 4) for i in range(109)) if n < END_OF_CHAIN]
    dif = _u32(h, 68)
    for _ in range(_u32(h, 72)):
        page = sec(dif)
        fat_ids += [n for n in (_u32(page, i) for i in range(0, ss - 4, 4)) if n < END_OF_CHAIN]
        dif = _u32(page, ss - 4)
    fat_ids = fat_ids[:_u32(h, 44)]
    fat = [_u32(sec(i), o) for i in fat_ids for o in range(0, ss, 4)]

    def chain(start: int, table: list[int], get, size: int | None) -> bytes:
        parts, seen, i, total = [], set(), start, 0
        while i < END_OF_CHAIN:
            _assert(i not in seen and i < len(table), "Excelのストリームが破損しています")
            seen.add(i)
            part = get(i)
            parts.append(part)
            total += len(part)
            if size is not None and total >= size:
                break
            i = table[i]
        _assert(size is None or total >= size, "Excelのストリームが途中で終了しています")
        data = b"".join(parts)
        return data if size is None else data[:size]

    directory = chain(_u32(h, 48), fat, sec, None)
    entries = []
    for i in range(0, len(directory) - 127, 128):
        p = directory[i:i + 128]
        length = _u16(p, 64)
        if 2 <= length <= 64:
            entries.append({"name": p[:length - 2].decode("utf-16-le"), "type": p[66], "start": _u32(p, 116), "size": _u32(p, 120)})
    book = next((e for e in entries if e["type"] == 2 and e["name"].lower() in ("workbook", "book")), None)
    _assert(book, "ExcelのWorkbookストリームが見つかりません")
    if book["size"] >= _u32(h, 56):
        return chain(book["start"], fat, sec, book["size"])
    root = next((e for e in entries if e["type"] == 5), None)
    _assert(root, "Excelのルートが見つかりません")
    mini = chain(root["start"], fat, sec, root["size"])
    mini_fat_bytes = chain(_u32(h, 60), fat, sec, _u32(h, 64) * ss)
    mini_fat = [_u32(mini_fat_bytes, i) for i in range(0, len(mini_fat_bytes) - 3, 4)]
    return chain(book["start"], mini_fat, lambda i: mini[i * ms:(i + 1) * ms], book["size"])


def _sst(chunks: list[bytes]) -> list[str]:
    """共有文字列（SST と続きの CONTINUE）を読む（HTML の sstParse）。"""
    state = {"ci": 0, "pos": 8}

    def advance() -> None:
        state["ci"] += 1
        state["pos"] = 0
        _assert(state["ci"] < len(chunks), "Excelの文字列情報が途中で終了しました")

    def byte() -> int:
        if state["pos"] >= len(chunks[state["ci"]]):
            advance()
        value = chunks[state["ci"]][state["pos"]]
        state["pos"] += 1
        return value

    def read(n: int) -> int:
        return sum(byte() << (8 * i) for i in range(n))

    count = _u32(chunks[0], 4)
    _assert(count < 2_000_000, "Excelの文字列数が多すぎます")
    strings = []
    for _ in range(count):
        length, flag = read(2), read(1)
        wide = flag & 1
        rich = read(2) if flag & 8 else 0
        ext = read(4) if flag & 4 else 0
        chars = []
        for _ in range(length):
            if state["pos"] >= len(chunks[state["ci"]]):
                advance()
                wide = byte() & 1
            _assert(state["pos"] + (2 if wide else 1) <= len(chunks[state["ci"]]), "未対応のExcel文字列境界です")
            chars.append(chr(read(2 if wide else 1)))
        for _ in range(rich * 4 + ext):
            byte()
        strings.append("".join(chars))
    return strings


def rk_value(v: int) -> float:
    """RK 形式の数値（HTML の rk）。"""
    if v & 2:
        signed = v - 2**32 if v >= 2**31 else v
        n = float(signed >> 2)
    else:
        n = struct.unpack("<d", struct.pack("<II", 0, v & 0xFFFFFFFC))[0]
    return n / 100 if v & 1 else n


def parse_xls(raw: bytes) -> list[list]:
    """「商品」シート（無ければ先頭のシート）のセルを行ごとに返す。文字列か数値（float）。"""
    b = _extract_workbook(raw)
    records = []
    p = 0
    while p + 4 <= len(b):
        t, n = _u16(b, p), _u16(b, p + 2)
        _assert(p + 4 + n <= len(b), "Excelレコードが破損しています")
        records.append((t, p, b[p + 4:p + 4 + n]))
        p += 4 + n
    tabs, strings = [], []
    i = 0
    while i < len(records):
        t, _, d = records[i]
        if t == 0x85:
            n, wide = d[6], d[7] & 1
            name = d[8:8 + 2 * n].decode("utf-16-le") if wide else d[8:8 + n].decode("latin-1")
            tabs.append({"name": name, "p": _u32(d, 0)})
        if t == 0xFC:
            chunks = [d]
            while i + 1 < len(records) and records[i + 1][0] == 0x3C:
                i += 1
                chunks.append(records[i][2])
            strings = _sst(chunks)
        _assert(t != 0x2F, "パスワード付きExcelは対応していません")
        i += 1
    tab = next((x for x in tabs if x["name"] == "商品"), tabs[0] if tabs else None)
    _assert(tab, "Excelにワークシートがありません")
    start = next((k for k, rec in enumerate(records) if rec[1] == tab["p"]), -1)
    _assert(start >= 0, "対象シートが見つかりません")
    cells: dict[int, dict[int, object]] = {}

    def put(r: int, c: int, v) -> None:
        if c > 100 or r > 100000:
            return
        cells.setdefault(r, {})[c] = v

    for t, _, d in records[start + 1:]:
        if t == 10:
            break
        if t == 0xFD:
            index = _u32(d, 6)
            put(_u16(d, 0), _u16(d, 2), strings[index] if index < len(strings) else "")
        elif t == 0x203:
            put(_u16(d, 0), _u16(d, 2), _f64(d, 6))
        elif t == 0x27E:
            put(_u16(d, 0), _u16(d, 2), rk_value(_u32(d, 6)))
        elif t == 0xBD:
            r, c = _u16(d, 0), _u16(d, 2)
            q = 4
            while q + 6 <= len(d) - 2:
                put(r, c, rk_value(_u32(d, q + 2)))
                c += 1
                q += 6
        elif t == 0x204:
            n, wide = _u16(d, 6), d[8] & 1
            put(_u16(d, 0), _u16(d, 2), d[9:9 + n * 2].decode("utf-16-le") if wide else d[9:9 + n].decode("latin-1"))
        elif t == 6 and _u16(d, 12) != 65535:
            put(_u16(d, 0), _u16(d, 2), _f64(d, 6))
    rows = []
    for r in sorted(cells):
        row = cells[r]
        rows.append([row.get(c, "") for c in range(max(row) + 1)])
    return rows


# ---- 定番在庫と注文 ----


def js_number(text: str) -> float:
    """JavaScript の Number(文字列)。解釈できなければ NaN。空文字は 0。"""
    s = text.strip()
    if s == "":
        return 0.0
    if re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", s):
        return float(s)
    if re.fullmatch(r"[+-]?Infinity", s):
        return -math.inf if s.startswith("-") else math.inf
    for prefix, base in (("0x", 16), ("0o", 8), ("0b", 2)):
        if s[:2].lower() == prefix:
            try:
                return float(int(s[2:], base))
            except ValueError:
                return math.nan
    return math.nan


def _is_integer(n: float) -> bool:
    return math.isfinite(n) and float(n).is_integer()


def _cell(row: list, index: int):
    return row[index] if 0 <= index < len(row) else None


def stock_data(rows: list[list]) -> dict:
    """HTML の stockData。WebCD をキーにした在庫。数量が空欄・負数・小数なら None。"""
    _assert(rows, "定番在庫に商品がありません")
    head = [nf(x) for x in rows[0]]
    _assert(
        all(i < len(head) and head[i].lower() == col.lower() for i, col in enumerate(STOCK_COLUMNS)),
        "定番在庫のA～J列が想定と異なります。商品CD・WebCD・商品名・規格・仕入先CD・仕入先名・在庫横浜・在庫八尾・在庫八尾2・在庫西の順にしてください。",
    )

    def qty(row: list, index: int):
        raw = nf(_cell(row, index))
        if raw == "":
            return None
        n = js_number(raw.replace(",", ""))
        return int(n) if _is_integer(n) and n >= 0 else None

    stock: dict[str, dict] = {}
    for row in rows[1:]:
        code = nf(_cell(row, 1))
        if not code:
            continue
        _assert(code not in stock, "定番在庫のWebCDが重複しています: " + code)
        stock[code] = stock_item(
            code=code,
            jan=nf(_cell(row, 0)),
            name=nf(_cell(row, 2)),
            spec=nf(_cell(row, 3)),
            supplier=nf(_cell(row, 5)),
            g=qty(row, 6),
            h=qty(row, 7),
            i=qty(row, 8),
            j=qty(row, 9),
        )
    _assert(stock, "定番在庫に商品がありません")
    return stock


def japan_date(value: str) -> str:
    """注文日時を日本時間の日付にする。時差の無い日時は日本時間とみなす（HTML を JST の PC で動かしたときと同じ）。"""
    text = nf(value)
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            moment = datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
        else:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=JST)
    except ValueError as exc:
        raise InputError("Amazon注文日の形式が不正です: " + js_str_or(value)) from exc
    return moment.astimezone(JST).date().isoformat()


def js_str_or(value) -> str:
    return "" if value is None else str(value)


def order_data(rows: list[list]) -> dict:
    """HTML の orderData。キャンセルと、同じ明細IDの2行目以降を除く。"""
    _assert(rows, "注文がありません")
    head = [nf(x).lower() for x in rows[0]]

    def idx(key: str) -> int:
        return head.index(key) if key in head else -1

    for key in ORDER_REQUIRED:
        _assert(idx(key) >= 0, "Amazon注文ファイルに " + key + " 列がありません")
    out, seen, cancelled = [], set(), 0
    for row in rows[1:]:
        sku = nf(_cell(row, idx("sku")))
        if not sku:
            continue
        q = js_number(nf(_cell(row, idx("quantity-purchased"))))
        _assert(_is_integer(q) and q > 0, "注文数量が不正です: " + sku)
        status = " ".join(nf(_cell(row, idx(k))) for k in ("order-status", "item-status", "shipment-status"))
        if CANCELLED.search(status):
            cancelled += 1
            continue
        item_id = nf(_cell(row, idx("order-item-id")))
        if item_id and item_id in seen:
            continue
        if item_id:
            seen.add(item_id)
        out.append({"sku": sku, "name": nf(_cell(row, idx("product-name"))), "date": japan_date(_cell(row, idx("purchase-date"))), "q": int(q)})
    _assert(out, "注文がありません")
    return {"rows": out, "cancelled": cancelled}


def read_stock_file(path: Path) -> dict:
    raw = Path(path).read_bytes()
    rows = parse_xls(raw) if str(path).lower().endswith(".xls") else parse_delimited(decode_text(raw))
    return stock_data(rows)


def read_orders_file(path: Path) -> dict:
    return order_data(parse_delimited(decode_text(Path(path).read_bytes())))
