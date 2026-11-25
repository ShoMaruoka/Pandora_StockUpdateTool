"""Amazon の注文の読み取り（Orders v2026-01-01 getOrder）と出荷通知（Orders v0 confirmShipment）。

認証と秘密情報の伏せ字は、在庫更新の amazon_listings を使う（このファイルからは変更しない）。
購入者の個人情報（BUYER、RECIPIENT）は読まない。
仕様: docs/Amazon出荷通知_仕様.md
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import amazon_listings as al

INCLUDED_DATA = ("FULFILLMENT",)
# 呼び出しの上限: getOrder は毎秒0.5回（瞬間30回）、confirmShipment は毎秒2回（瞬間10回）
GET_ORDER_INTERVAL = 2.0
CONFIRM_INTERVAL = 0.5
RETRY_WAITS = (2, 5, 10)  # 429 のときに待つ秒数
TOKEN_LIFETIME = 50 * 60  # アクセストークンは1時間で切れるので、50分で取り直す


class OrdersError(Exception):
    """getOrder が続けられない応答（404 以外）を返した。status 0 は通信エラー。"""

    def __init__(self, status: int, reason: str):
        super().__init__(f"Amazon の注文を読めませんでした ({status}): {reason}")
        self.status = status
        self.reason = reason


@dataclass
class ShipmentResult:
    status: int  # 0 は通信エラー
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 204


def shipment_body(t940_id: int, carrier: dict, tracking: str, ship_date: str, items: list[dict]) -> dict:
    """confirmShipment の本文。packageReferenceId は T940 の ID を数字の文字列で送る。"""
    detail = {"packageReferenceId": str(int(t940_id))}
    for key in ("carrierCode", "carrierName", "shippingMethod"):
        if carrier.get(key):
            detail[key] = carrier[key]
    detail["trackingNumber"] = tracking
    detail["shipDate"] = ship_date
    detail["orderItems"] = [{"orderItemId": str(i["orderItemId"]), "quantity": int(i["quantity"])} for i in items]
    return {"marketplaceId": al.MARKETPLACE_ID, "packageDetail": detail}


class OrdersClient:
    def __init__(self, store: dict | None = None, *, opener=urlopen, sleep=time.sleep, clock=time.monotonic, refresh=None):
        self.store = store if store is not None else al._load_store()
        self._open = opener
        self._sleep = sleep
        self._clock = clock
        self._refresh = refresh or al._access_token
        self._last_call: dict[str, float] = {}
        if not self.store.get("access_token"):
            self._refresh(self.store)
        self._token_time = self._clock()

    def get_order(self, order_id: str) -> dict | None:
        """注文を読む。無ければ None。それ以外の失敗は OrdersError。"""
        query = urlencode({"includedData": ",".join(INCLUDED_DATA)})
        path = f"/orders/2026-01-01/orders/{quote(order_id)}?{query}"
        status, body = self._call("getOrder", GET_ORDER_INTERVAL, "GET", path, None)
        if status == 404:
            return None
        if status != 200:
            raise OrdersError(status, body)
        return json.loads(body)["order"]

    def confirm_shipment(self, order_id: str, body: dict) -> ShipmentResult:
        """出荷通知を1件送る。結果の扱い（続ける、止める）は呼び出し側が決める。"""
        path = f"/orders/v0/orders/{quote(order_id)}/shipmentConfirmation"
        status, text = self._call("confirmShipment", CONFIRM_INTERVAL, "POST", path, body)
        return ShipmentResult(status, "" if status == 204 else text)

    def _call(self, name: str, interval: float, method: str, path: str, body: dict | None) -> tuple[int, str]:
        for attempt in range(len(RETRY_WAITS) + 1):
            self._wait_turn(name, interval)
            try:
                with self._open(self._request(method, path, body), timeout=60) as response:
                    return response.status, response.read().decode("utf-8")
            except HTTPError as exc:
                if exc.code == 429 and attempt < len(RETRY_WAITS):
                    self._sleep(RETRY_WAITS[attempt])
                    continue
                return exc.code, self._reason(exc.read())
            except (URLError, TimeoutError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                return 0, al._redact(f"Amazon へ接続できません: {reason}", self.store)
        raise AssertionError("unreachable")

    def _request(self, method: str, path: str, body: dict | None) -> Request:
        if self._clock() - self._token_time >= TOKEN_LIFETIME:
            self._refresh(self.store)
            self._token_time = self._clock()
        headers = {
            "x-amz-access-token": self.store["access_token"],
            "user-agent": al.USER_AGENT,
            "accept": "application/json",
        }
        data = None
        if body is not None:
            headers["content-type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        return Request(al.ENDPOINT + path, data=data, headers=headers, method=method)

    def _wait_turn(self, name: str, interval: float) -> None:
        last = self._last_call.get(name)
        if last is not None:
            remaining = interval - (self._clock() - last)
            if remaining > 0:
                self._sleep(remaining)
        self._last_call[name] = self._clock()

    def _reason(self, raw: bytes) -> str:
        text = raw.decode("utf-8", errors="replace")
        try:
            errors = json.loads(text).get("errors") or []
            parts = [": ".join(str(e.get(k)) for k in ("code", "message", "details") if e.get(k)) for e in errors]
            text = " / ".join(p for p in parts if p) or text
        except (ValueError, AttributeError):
            pass
        return al._redact(text, self.store)[:500]
