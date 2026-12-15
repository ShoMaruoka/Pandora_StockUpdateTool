"""Yahoo!ショッピングの注文 API（XML）とトークンの更新。

仕様: docs/楽天注文更新_仕様.md「Yahoo の自動での条件」
- 認証ファイル yahoo_order.json（client_id・client_secret・refresh_token・seller_id）
- リフレッシュトークンでアクセストークンを取る。新しいリフレッシュトークンが返れば安全に書き戻す
- 呼び出しの間を 1 秒あける。500・503・429・通信エラーは待って 1 回だけやり直す
- 秘密情報は例外・ログに出さない
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from secrets_dir import config_path

TOKEN_URL = "https://auth.login.yahoo.co.jp/yconnect/v2/token"
API = "https://circus.shopping.yahooapis.jp/ShoppingWebService/V1/"
CONFIG_NAME = "yahoo_order.json"
REQUIRED_KEYS = ("client_id", "client_secret", "refresh_token", "seller_id")
LIST_FIELDS = "OrderId,OrderTime,StoreStatus,ShipDate,ShipCompanyCode,ShipInvoiceNumber1,ShipInvoiceNumber2"
LIST_MAX = 2000
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
INTERVAL_SECONDS = 1.0
RETRY_WAIT_SECONDS = 10.0
TIMEOUT_SECONDS = 60
REAUTH_HINT = (
    "Yahoo のリフレッシュトークンが使えません。今のツール（RakutenOrderUP）の「Yahooトークン更新」と同じ手順で"
    "認可し直し、新しいリフレッシュトークンを yahoo_order.json の refresh_token に入れてください。"
)


class YahooStop(Exception):
    """Yahoo の処理を止める異常（認証・通信・5xx・検索の失敗）。"""


class YahooOrderError(Exception):
    """その注文だけのエラー。"""


@dataclass(frozen=True)
class YahooOrder:
    order_id: str
    order_time: datetime | None
    store_status: int
    ship_date: date | None
    ship_company: str
    invoices: tuple[str, ...]


def load_config(path: Path | None = None) -> tuple[dict, Path]:
    path = Path(path) if path else config_path(CONFIG_NAME)
    if not path.exists():
        raise SystemExit(f"認証ファイルがありません: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    missing = [k for k in REQUIRED_KEYS if not str(data.get(k) or "").strip()]
    if missing:
        raise SystemExit(f"{path.name} に足りない項目: {', '.join(missing)}")
    return data, path


def save_refresh_token(path: Path, config: dict, refresh_token: str) -> None:
    """一時ファイルに書いてから置き換える（途中で落ちても元のファイルを壊さない）。"""
    data = dict(config)
    data["refresh_token"] = refresh_token
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    config["refresh_token"] = refresh_token


def urllib_send(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b""


class Yahoo:
    def __init__(self, config: dict, config_file: Path | None = None, *, send=urllib_send, sleep=time.sleep,
                 clock=time.monotonic, interval: float = INTERVAL_SECONDS, retry_wait: float = RETRY_WAIT_SECONDS):
        self._config = config
        self._config_file = config_file
        self._send = send
        self._sleep = sleep
        self._clock = clock
        self._interval = interval
        self._retry_wait = retry_wait
        self._last = None
        self._token = ""
        self.seller_id = str(config["seller_id"])

    def _secrets(self) -> list[str]:
        values = [self._config.get(k) for k in ("client_id", "client_secret", "refresh_token")] + [self._token]
        return [str(v) for v in values if v]

    def _hide(self, text: str) -> str:
        for value in self._secrets():
            text = text.replace(value, "***")
        return text

    def _space(self) -> None:
        if self._last is not None:
            wait = self._interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def _call(self, url: str, headers: dict, body: bytes) -> tuple[int, bytes]:
        for attempt in range(2):
            self._space()
            try:
                status, raw = self._send("POST", url, headers, body)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                if attempt == 0:
                    self._sleep(self._retry_wait)
                    continue
                raise YahooStop("通信エラー: " + self._hide(str(exc))) from None
            if status in RETRY_STATUSES and attempt == 0:
                self._sleep(self._retry_wait)
                continue
            return status, raw
        raise YahooStop("やり直しても応答が得られません")  # pragma: no cover

    # ---- トークン ----

    def refresh(self) -> None:
        basic = base64.b64encode(f"{self._config['client_id']}:{self._config['client_secret']}".encode()).decode()
        body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": self._config["refresh_token"]}).encode()
        status, raw = self._call(TOKEN_URL, {"Authorization": "Basic " + basic,
                                             "Content-Type": "application/x-www-form-urlencoded"}, body)
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = {}
        if status != 200 or not data.get("access_token"):
            reason = self._hide(f"{status} {data.get('error', '')} {data.get('error_description', '')}".strip())
            if status in (400, 401):
                raise YahooStop(f"トークンを更新できません（{reason}）。{REAUTH_HINT}")
            raise YahooStop(f"トークンを更新できません（{reason}）")
        self._token = data["access_token"]
        new_refresh = data.get("refresh_token")
        if new_refresh and new_refresh != self._config["refresh_token"] and self._config_file:
            save_refresh_token(self._config_file, self._config, new_refresh)

    # ---- 共通 ----

    def _post(self, name: str, xml_body: str) -> ET.Element:
        if not self._token:
            self.refresh()
        url = API + name
        headers = {"Authorization": "Bearer " + self._token, "Content-Type": "application/x-www-form-urlencoded"}
        status, raw = self._call(url, headers, xml_body.encode("utf-8"))
        root = _parse(raw)
        if status in (401, 403):
            raise YahooStop(f"{name} の認証エラー（{status}）: " + self._hide(_errors(root)))
        if status in RETRY_STATUSES:
            raise YahooStop(f"Yahoo のサーバーエラー（{status}）: " + self._hide(_errors(root)))
        if status != 200 or _has_error(root):
            raise YahooOrderError(f"{name} {status}: " + self._hide(_errors(root)))
        return root

    # ---- 読み取り ----

    def list_orders(self, store_status: int, order_from: datetime, order_to: datetime) -> list[YahooOrder]:
        body = build_list_xml(self.seller_id, store_status, order_from, order_to)
        try:
            root = self._post("orderList", body)
        except YahooOrderError as exc:
            raise YahooStop(f"注文の検索に失敗: {exc}") from None
        return parse_list(root)

    # ---- 更新 ----

    def change_order(self, order_id: str, *, ship_date: date | None = None, store_status: int | None = None,
                     ship_company: str = "", invoices: tuple[str, ...] = ()) -> None:
        self._post("orderChange", build_change_xml(self.seller_id, order_id, ship_date=ship_date,
                                                   store_status=store_status, ship_company=ship_company,
                                                   invoices=invoices))

    def ship_status_processing(self, order_id: str) -> None:
        self._post("orderShipStatusChange", build_ship_status_xml(self.seller_id, order_id))


# ---- XML ----

def _xml(root: ET.Element) -> str:
    return '<?xml version="1.0" encoding="utf-8"?>' + ET.tostring(root, encoding="unicode")


def _sub(parent: ET.Element, tag: str, text=None) -> ET.Element:
    el = ET.SubElement(parent, tag)
    if text is not None:
        el.text = str(text)
    return el


def build_list_xml(seller_id: str, store_status: int, order_from: datetime, order_to: datetime) -> str:
    req = ET.Element("Req")
    search = _sub(req, "Search")
    _sub(search, "Result", LIST_MAX)
    _sub(search, "Start", 1)
    cond = _sub(search, "Condition")
    _sub(cond, "OrderTimeFrom", order_from.strftime("%Y%m%d%H%M%S"))
    _sub(cond, "OrderTimeTo", order_to.strftime("%Y%m%d%H%M%S"))
    _sub(cond, "StoreStatus", store_status)
    _sub(search, "Field", LIST_FIELDS)
    _sub(req, "SellerId", seller_id)
    return _xml(req)


def build_change_xml(seller_id: str, order_id: str, *, ship_date: date | None = None, store_status: int | None = None,
                     ship_company: str = "", invoices: tuple[str, ...] = ()) -> str:
    if len(invoices) > 2:
        raise ValueError("Yahoo に送れる伝票番号は 2 つまで")
    req = ET.Element("Req")
    target = _sub(req, "Target")
    _sub(target, "OrderId", order_id)
    order = _sub(req, "Order")
    if store_status is not None:
        _sub(order, "StoreStatus", store_status)
    ship = _sub(order, "Ship")
    if ship_company:
        _sub(ship, "ShipCompanyCode", ship_company)
    for i, number in enumerate(invoices, start=1):
        _sub(ship, f"ShipInvoiceNumber{i}", number)
    if ship_date:
        _sub(ship, "ShipDate", ship_date.strftime("%Y%m%d"))
    _sub(req, "SellerId", seller_id)
    return _xml(req)


def build_ship_status_xml(seller_id: str, order_id: str) -> str:
    req = ET.Element("Req")
    target = _sub(req, "Target")
    _sub(target, "OrderId", order_id)
    _sub(target, "IsPointFix", "true")
    order = _sub(req, "Order")
    ship = _sub(order, "Ship")
    _sub(ship, "ShipStatus", 2)
    _sub(req, "SellerId", seller_id)
    return _xml(req)


def _parse(raw: bytes) -> ET.Element:
    try:
        return ET.fromstring(raw or b"<Empty/>")
    except ET.ParseError:
        el = ET.Element("Unparsed")
        el.text = raw[:300].decode("utf-8", "replace")
        return el


def _has_error(root: ET.Element) -> bool:
    if root.tag in ("Error", "Unparsed"):
        return True
    if root.find(".//Error") is not None:
        return True
    status = root.findtext(".//Status")
    return bool(status) and status.strip().upper() not in ("OK",)


def _errors(root: ET.Element) -> str:
    parts = []
    for err in ([root] if root.tag == "Error" else root.findall(".//Error")):
        parts.append(f"{err.findtext('Code') or ''} {err.findtext('Message') or ''}".strip())
    if root.tag == "Unparsed" and root.text:
        parts.append(root.text)
    status = root.findtext(".//Status")
    if status and not parts:
        parts.append(f"Status={status}")
    return " / ".join(p for p in parts if p) or "(内容なし)"


def _date(text: str | None) -> date | None:
    text = (text or "").strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:10] if "-" in text else text[:8], fmt).date()
        except ValueError:
            continue
    return None


def _datetime(text: str | None) -> datetime | None:
    text = (text or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y%m%d%H%M%S"):
        try:
            value = datetime.strptime(text, fmt)
            return value.replace(tzinfo=None)
        except ValueError:
            continue
    return None


def parse_list(root: ET.Element) -> list[YahooOrder]:
    orders = []
    for info in root.iter("OrderInfo"):
        invoices = tuple(n for n in (info.findtext("ShipInvoiceNumber1"), info.findtext("ShipInvoiceNumber2"))
                         if n and n.strip())
        orders.append(YahooOrder(
            order_id=(info.findtext("OrderId") or "").strip(),
            order_time=_datetime(info.findtext("OrderTime")),
            store_status=int((info.findtext("StoreStatus") or "0").strip() or 0),
            ship_date=_date(info.findtext("ShipDate")),
            ship_company=(info.findtext("ShipCompanyCode") or "").strip(),
            invoices=tuple(n.strip() for n in invoices),
        ))
    return orders
