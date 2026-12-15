"""楽天 RMS（楽天ペイ受注API 2.0）の呼び出し。

仕様: docs/楽天注文更新_仕様.md「送信の結果」「Open Questions 17」
- 認証は ESA Base64(serviceSecret:licenseKey)
- 呼び出しの間を 1 秒あける。500・503・429・通信エラーは待って 1 回だけやり直す。だめなら止める
- 401・403 はやり直さずに止める
- 秘密情報は例外・ログに出さない
"""
from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from secrets_dir import config_path

BASE = "https://api.rms.rakuten.co.jp/es"
ORDER = BASE + "/2.0/order/"
EXPIRY = BASE + "/1.0/license-management/license-key/expiry-date"
GET_ORDER_VERSION = 9
PAGE_SIZE = 100
GET_ORDER_CHUNK = 100
NO_SUBSTATUS = -1  # searchOrder でサブステータスなしを表す値
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
STOP_STATUSES = frozenset({401, 403})
INTERVAL_SECONDS = 1.0
RETRY_WAIT_SECONDS = 10.0
TIMEOUT_SECONDS = 60


class RmsStop(Exception):
    """その店舗を止める異常（認証・通信・5xx・検索の失敗）。"""


class RmsOrderError(Exception):
    """その注文だけのエラー。次の注文は続ける。"""


@dataclass(frozen=True)
class Shipping:
    detail_id: int | None
    number: str
    company: str
    date: str


@dataclass(frozen=True)
class Package:
    basket_id: int
    shippings: tuple[Shipping, ...]


@dataclass(frozen=True)
class Order:
    number: str
    progress: int
    substatus_id: int | None
    order_date: date | None
    memo: str
    delivery_date: str
    packages: tuple[Package, ...] = field(default=())

    @property
    def shipping_date(self) -> str:
        """最初の発送明細の発送日（今のツールと同じく 1 件目を見る）。"""
        for package in self.packages:
            for shipping in package.shippings:
                return shipping.date or ""
        return ""


def load_secret(file_name: str, path: Path | None = None) -> dict:
    path = Path(path) if path else config_path(file_name)
    if not path.exists():
        raise SystemExit(f"認証ファイルがありません: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    missing = [k for k in ("service_secret", "license_key") if not str(data.get(k) or "").strip()]
    if missing:
        raise SystemExit(f"{path.name} に足りない項目: {', '.join(missing)}")
    return data


def auth_header(service_secret: str, license_key: str) -> str:
    return "ESA " + base64.b64encode(f"{service_secret}:{license_key}".encode("utf-8")).decode("ascii")


def urllib_send(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b""


class Rms:
    def __init__(self, service_secret: str, license_key: str, *, send=urllib_send, sleep=time.sleep,
                 clock=time.monotonic, interval: float = INTERVAL_SECONDS, retry_wait: float = RETRY_WAIT_SECONDS):
        self._secrets = (service_secret, license_key)
        self._header = auth_header(service_secret, license_key)
        self._send = send
        self._sleep = sleep
        self._clock = clock
        self._interval = interval
        self._retry_wait = retry_wait
        self._last = None

    # ---- 共通 ----

    def _hide(self, text: str) -> str:
        for value in (*self._secrets, self._header, self._header.removeprefix("ESA ")):
            if value:
                text = text.replace(value, "***")
        return text

    def _space(self) -> None:
        if self._last is not None:
            wait = self._interval - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def _request(self, method: str, url: str, payload=None) -> dict:
        headers = {"Authorization": self._header, "Content-Type": "application/json; charset=utf-8"}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        for attempt in range(2):
            self._space()
            try:
                status, raw = self._send(method, url, headers, body)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                if attempt == 0:
                    self._sleep(self._retry_wait)
                    continue
                raise RmsStop("通信エラー: " + self._hide(str(exc))) from None
            if status in RETRY_STATUSES and attempt == 0:
                self._sleep(self._retry_wait)
                continue
            data = _json(raw)
            if status in STOP_STATUSES:
                raise RmsStop(f"認証エラー（{status}）: " + self._hide(_messages(data)))
            if status in RETRY_STATUSES:
                raise RmsStop(f"楽天のサーバーエラー（{status}）: " + self._hide(_messages(data)))
            if status != 200:
                raise RmsOrderError(f"{status}: " + self._hide(_messages(data)))
            errors = [m for m in data.get("MessageModelList") or [] if str(m.get("messageType")).upper() == "ERROR"]
            if errors:
                raise RmsOrderError(self._hide(_messages({"MessageModelList": errors})))
            return data
        raise RmsStop("やり直しても応答が得られません")  # pragma: no cover

    def _post(self, name: str, payload: dict) -> dict:
        return self._request("POST", ORDER + name + "/", payload)

    def _read(self, name: str, payload: dict) -> dict:
        """読み取り。注文ごとのエラーでも、検索・取得の失敗は止める。"""
        try:
            return self._post(name, payload)
        except RmsOrderError as exc:
            raise RmsStop(f"{name} に失敗: {exc}") from None

    # ---- 読み取り ----

    def license_expiry(self) -> datetime:
        url = EXPIRY + "?licenseKey=" + urllib.parse.quote(self._secrets[1])
        try:
            data = self._request("GET", url)
        except RmsOrderError as exc:
            raise RmsStop(f"licenseKey の期限を読めません: {exc}") from None
        text = str(data.get("expiryDate") or "")
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            raise RmsStop(f"licenseKey の期限の形が違います: {text}") from None

    def search_orders(self, progresses: list[int], substatus_ids: list[int], start: datetime, end: datetime,
                      date_type: int = 1) -> list[str]:
        numbers: list[str] = []
        page = 1
        while True:
            data = self._read("searchOrder", {
                "orderProgressList": progresses,
                "subStatusIdList": substatus_ids,
                "dateType": date_type,
                "startDatetime": _rms_time(start),
                "endDatetime": _rms_time(end),
                "PaginationRequestModel": {"requestRecordsAmount": PAGE_SIZE, "requestPage": page},
            })
            numbers.extend(data.get("orderNumberList") or [])
            pages = int((data.get("PaginationResponseModel") or {}).get("totalPages") or 1)
            if page >= pages:
                return numbers
            page += 1

    def get_orders(self, numbers: list[str]) -> list[Order]:
        orders: list[Order] = []
        for i in range(0, len(numbers), GET_ORDER_CHUNK):
            chunk = numbers[i:i + GET_ORDER_CHUNK]
            data = self._read("getOrder", {"orderNumberList": chunk, "version": GET_ORDER_VERSION})
            orders.extend(parse_order(o) for o in data.get("OrderModelList") or [])
        return orders

    # ---- 更新 ----

    def update_memo(self, number: str, memo: str, delivery_date: str = "") -> None:
        payload = {"orderNumber": number, "memo": memo}
        if delivery_date:
            payload["deliveryDate"] = delivery_date
        self._post("updateOrderMemo", payload)

    def update_shipping(self, number: str, basket_id: int, shippings: list[Shipping]) -> None:
        """発送情報。detail_id があれば今の発送明細を更新し、無ければ足す。"""
        models = []
        for s in shippings:
            model = {"deliveryCompany": s.company or "1000"}
            if s.detail_id:
                model["shippingDetailId"] = s.detail_id
            if s.number:
                model["shippingNumber"] = s.number
            if s.date:
                model["shippingDate"] = s.date
            models.append(model)
        self._post("updateOrderShippingAsync", {"OrderShippingModelList": [{
            "orderNumber": number,
            "BasketidModelList": [{"basketId": basket_id, "ShippingModelList": models}],
        }]})

    def update_substatus(self, number: str, substatus_id: int) -> None:
        self._post("updateOrderSubStatus", {"subStatusId": substatus_id, "orderNumberList": [number]})


def parse_order(o: dict) -> Order:
    packages = []
    for p in o.get("PackageModelList") or []:
        shippings = tuple(
            Shipping(
                detail_id=s.get("shippingDetailId"),
                number=str(s.get("shippingNumber") or ""),
                company=str(s.get("deliveryCompany") or ""),
                date=str(s.get("shippingDate") or ""),
            )
            for s in p.get("ShippingModelList") or []
        )
        packages.append(Package(basket_id=p.get("basketId"), shippings=shippings))
    return Order(
        number=str(o.get("orderNumber") or ""),
        progress=int(o.get("orderProgress") or 0),
        substatus_id=o.get("subStatusId"),
        order_date=_date(o.get("orderDatetime")),
        memo=str(o.get("memo") or ""),
        delivery_date=str(o.get("deliveryDate") or ""),
        packages=tuple(packages),
    )


def _rms_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S+0900")


def _date(value) -> date | None:
    text = str(value or "")
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _json(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"raw": raw[:300].decode("utf-8", "replace")}
    return data if isinstance(data, dict) else {"raw": str(data)[:300]}


def _messages(data: dict) -> str:
    parts = []
    for m in data.get("MessageModelList") or []:
        parts.append(f"{m.get('messageCode')} {m.get('message')}")
    for m in data.get("errors") or []:
        parts.append(f"{m.get('code')} {m.get('message')}")
    results = data.get("Results")
    if isinstance(results, dict):
        parts.append(f"{results.get('errorCode')} {results.get('message')}")
    if not parts and data.get("raw"):
        parts.append(str(data["raw"]))
    return " / ".join(parts) or "(内容なし)"
