"""Yahoo!ショッピングの注文 API（XML）とトークンの更新。

仕様: docs/楽天注文更新_仕様.md「Yahoo の自動での条件」
- 認証ファイル yahoo_order.json（client_id・client_secret・refresh_token・seller_id）
- リフレッシュトークンでアクセストークンを取る。新しいリフレッシュトークンが返れば安全に書き戻す
- 注文 API は、公開鍵認証なしだと認可から最大 12 時間で使えなくなる（トークンを取り直しても延びない。px-04102）。
  yahoo_order.json に public_key_file・public_key_version があれば公開鍵認証を付ける（4 週間に延びる）
  https://developer.yahoo.co.jp/webapi/shopping/help/
- 呼び出しの間を 1 秒あける。500・503・429・通信エラーは待って 1 回だけやり直す
- 秘密情報は例外・ログに出さない
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from secrets_dir import config_path

AUTH_URL = "https://auth.login.yahoo.co.jp/yconnect/v2/authorization"
REDIRECT_URI = "https://www.yahoo.co.jp/"  # この Client ID に登録済みの戻り先（RakutenOrderUP と同じ）
TOKEN_URL = "https://auth.login.yahoo.co.jp/yconnect/v2/token"
API = "https://circus.shopping.yahooapis.jp/ShoppingWebService/V1/"
CONFIG_NAME = "yahoo_order.json"
REQUIRED_KEYS = ("client_id", "client_secret", "refresh_token", "seller_id")
LIST_FIELDS = "OrderId,OrderTime,StoreStatus,ShipStatus,ShipDate,ShipCompanyCode,ShipInvoiceNumber1,ShipInvoiceNumber2"
LIST_MAX = 2000
NOTES_MAX_BYTES = 1500  # orderChange の Notes（社内メモ）の上限。数え方は資料に無いので UTF-8 で数える
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
INTERVAL_SECONDS = 1.0
RETRY_WAIT_SECONDS = 10.0
TIMEOUT_SECONDS = 60
REAUTH_HINT = (
    "Yahoo のリフレッシュトークンが使えません。"
    "サーバーで rakuten_order_update.exe --yahoo-auth を動かし、認可し直してください（導入手順書の 4-1）。"
)
SESSION_EXPIRED = "px-04102"
SESSION_HINT = (
    "Yahoo の認可の期限切れです（公開鍵認証なしは 12 時間、ありは 4 週間）。"
    "サーバーで rakuten_order_update.exe --yahoo-auth を動かし、認可し直してください（導入手順書の 4-1）。"
)
KEY_STATUS_HEADER = "x-sws-authorize-status"
KEY_OK = "authorized"
AUTH_PERIOD = timedelta(weeks=4)  # 公開鍵認証ありの認可の期限
AUTH_WARN_DAYS = 7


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
    ship_status: int | None = None  # 1 出荷可・2 出荷処理中・3 出荷済み・4 着荷済み。読めなければ None


def load_config(path: Path | None = None) -> tuple[dict, Path]:
    path = Path(path) if path else config_path(CONFIG_NAME)
    if not path.exists():
        raise SystemExit(f"認証ファイルがありません: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    missing = [k for k in REQUIRED_KEYS if not str(data.get(k) or "").strip()]
    if missing:
        raise SystemExit(f"{path.name} に足りない項目: {', '.join(missing)}")
    load_public_key(data, path.parent)
    return data, path


def load_public_key(config: dict, folder: Path):
    """公開鍵（設定が無ければ None）。片方だけの設定や読めない鍵は、12 時間後に止まる前にここで止める。"""
    name = str(config.get("public_key_file") or "").strip()
    version = str(config.get("public_key_version") or "").strip()
    if not name and not version:
        return None
    if not name or not version:
        raise SystemExit(f"{CONFIG_NAME} の public_key_file と public_key_version は両方入れてください")
    path = Path(folder) / name
    if not path.exists():
        raise SystemExit(f"Yahoo の公開鍵がありません: {path}")
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    try:
        key = load_pem_public_key(path.read_text(encoding="utf-8-sig").strip().encode("ascii"))
    except (ValueError, UnicodeError):
        key = None
    if not isinstance(key, RSAPublicKey):
        raise SystemExit(f"Yahoo の公開鍵を読めません（BEGIN PUBLIC KEY の行から貼り付けてください）: {path}")
    return key


def sign(public_key, seller_id: str, now: float) -> str:
    """X-sws-signature。「ストアアカウント:unixtimestamp」を公開鍵で暗号化して Base64（Yahoo の指定は PKCS1 v1.5）。"""
    from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15

    return base64.b64encode(public_key.encrypt(f"{seller_id}:{int(now)}".encode(), PKCS1v15())).decode()


def save_refresh_token(path: Path, config: dict, refresh_token: str, authorized_at: datetime | None = None) -> None:
    """一時ファイルに書いてから置き換える（途中で落ちても元のファイルを壊さない）。"""
    data = dict(config)
    data["refresh_token"] = refresh_token
    if authorized_at is not None:  # 認可し直したときだけ。トークンの書き戻しでは期限は延びない
        data["authorized_at"] = authorized_at.strftime("%Y-%m-%d %H:%M:%S")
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


def urllib_send(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes, dict]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, response.read(), dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b"", dict((exc.headers or {}).items())


class Yahoo:
    def __init__(self, config: dict, config_file: Path | None = None, *, send=urllib_send, sleep=time.sleep,
                 clock=time.monotonic, interval: float = INTERVAL_SECONDS, retry_wait: float = RETRY_WAIT_SECONDS,
                 wall=time.time):
        self._config = config
        self._config_file = config_file
        self._send = send
        self._sleep = sleep
        self._clock = clock
        self._interval = interval
        self._retry_wait = retry_wait
        self._last = None
        self._token = ""
        self._wall = wall
        self._public_key = load_public_key(config, config_file.parent) if config_file else None
        self._key_status = ""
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
                status, raw, *rest = self._send("POST", url, headers, body)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                if attempt == 0:
                    self._sleep(self._retry_wait)
                    continue
                raise YahooStop("通信エラー: " + self._hide(str(exc))) from None
            if status in RETRY_STATUSES and attempt == 0:
                self._sleep(self._retry_wait)
                continue
            self._note_key_status(rest[0] if rest else {})
            return status, raw
        raise YahooStop("やり直しても応答が得られません")  # pragma: no cover

    @property
    def key_status(self) -> str:
        return self._key_status

    @property
    def key_ok(self) -> bool:
        return self._key_status == KEY_OK

    def _note_key_status(self, headers: dict) -> None:
        """公開鍵認証の結果。失敗しても API は 200 を返し、12 時間後に止まるまで気づけないので画面に出す。"""
        status = next((str(v) for k, v in headers.items() if k.lower() == KEY_STATUS_HEADER), "")
        if self._public_key is None or not status or status == self._key_status:
            return
        self._key_status = status
        print(f"Yahoo 公開鍵認証: {status}" + ("" if status == KEY_OK else "（失敗。鍵の期限とバージョンを確かめる）"))

    # ---- トークン ----

    def _token_request(self, params: dict) -> tuple[int, dict]:
        basic = base64.b64encode(f"{self._config['client_id']}:{self._config['client_secret']}".encode()).decode()
        body = urllib.parse.urlencode(params).encode()
        status, raw = self._call(TOKEN_URL, {"Authorization": "Basic " + basic,
                                             "Content-Type": "application/x-www-form-urlencoded"}, body)
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = {}
        return status, data

    def authorize(self, code: str) -> str:
        """認可コードをトークンに替え、新しいリフレッシュトークンを返す。ファイルには書かない（確かめてから呼び出し側が書く）。"""
        status, data = self._token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI})
        if status != 200 or not data.get("access_token") or not data.get("refresh_token"):
            reason = self._hide(f"{status} {data.get('error', '')} {data.get('error_description', '')}".strip()).replace(code, "***")
            raise YahooStop(f"認可コードを使えません（{reason}）。コードは 1 回だけ・短い時間しか使えません。最初からやり直してください。")
        self._token = data["access_token"]
        return str(data["refresh_token"])

    def refresh(self) -> None:
        status, data = self._token_request({"grant_type": "refresh_token", "refresh_token": self._config["refresh_token"]})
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
        if self._public_key is not None:
            headers["X-sws-signature"] = sign(self._public_key, self.seller_id, self._wall())
            headers["X-sws-signature-version"] = str(self._config["public_key_version"]).strip()
        status, raw = self._call(url, headers, xml_body.encode("utf-8"))
        root = _parse(raw)
        if status in (401, 403):
            reason = f"{name} の認証エラー（{status}）: " + self._hide(_errors(root))
            if SESSION_EXPIRED in reason:
                reason += "。" + SESSION_HINT
                if self._public_key is not None and self._key_status != KEY_OK:
                    reason += f"公開鍵認証の結果: {self._key_status or '返答なし'}。"
            raise YahooStop(reason)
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

    def get_notes(self, order_id: str) -> str | None:
        """今の社内メモ。項目が返らなければ None（空のメモと区別し、書き込みで消さないため）。

        注文番号と社内メモだけを要求する（お客様の情報は読まない）。"""
        root = self._post("orderInfo", build_info_xml(self.seller_id, order_id))
        return parse_notes(root, order_id)

    # ---- 更新 ----

    def change_order(self, order_id: str, *, ship_date: date | None = None, store_status: int | None = None,
                     ship_company: str = "", invoices: tuple[str, ...] = (), notes: str | None = None) -> None:
        self._post("orderChange", build_change_xml(self.seller_id, order_id, ship_date=ship_date,
                                                   store_status=store_status, ship_company=ship_company,
                                                   invoices=invoices, notes=notes))

    def ship_status_processing(self, order_id: str) -> None:
        self._post("orderShipStatusChange", build_ship_status_xml(self.seller_id, order_id))


# ---- 認可し直し（--yahoo-auth） ----

def auth_url(client_id: str, state: str) -> str:
    return AUTH_URL + "?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT_URI, "scope": "openid",
        "state": state, "prompt": "login", "bail": "1"})


def read_code(text: str, state: str) -> str:
    """貼られた URL 全体か、コードだけを受け取る。"""
    text = text.strip().strip('"')
    if "?" not in text:
        if re.fullmatch(r"[A-Za-z0-9_-]+", text):
            return text
        raise YahooStop("認可コードがありません。ログインの後のアドレス欄の URL をそのまま貼ってください。")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(text).query)
    if query.get("state", [state])[0] != state:
        raise YahooStop("前に開いたログイン画面の URL です。今回開いた画面の URL を貼ってください。")
    if not query.get("code"):
        raise YahooStop("URL に code がありません。ログインと同意が済んでいるか確かめて、最初からやり直してください。")
    return query["code"][0]


def reauthorize(path: Path | None = None, *, ask=input, browse=webbrowser.open, now=datetime.now, make=Yahoo) -> None:
    """人がログインして認可し直し、yahoo_order.json の refresh_token を入れ替える。

    新しいトークンで注文を検索できることを確かめてから書く。失敗したときは元のファイルのまま。"""
    config, path = load_config(path)
    state = secrets.token_urlsafe(16)
    url = auth_url(config["client_id"], state)
    print("ブラウザーで Yahoo! JAPAN にログインし、同意してください（ストアの管理に使う Yahoo! JAPAN ID）。")
    print("開かないとき・別の PC で行うときは、次の URL を開いてください。")
    print(url)
    try:
        browse(url)
    except Exception:  # noqa: BLE001  ブラウザーが無くても URL を手で開ける
        pass
    print(f"Yahoo のトップページに移ったら、アドレス欄の URL（{REDIRECT_URI}?code=…）をすぐにコピーしてください。")
    code = read_code(ask("URL を貼って Enter: "), state)
    api = make(config, path)
    new_refresh = api.authorize(code)
    at = now()
    try:
        orders = api.list_orders(1, at - timedelta(days=1), at)
    except YahooStop as exc:
        raise YahooStop(f"認可はできましたが、注文を検索できません。{path.name} は変えていません。"
                        f"ログインした ID を確かめてください。{exc}") from None
    config, path = load_config(path)  # 待っている間に書き換わっていても、ほかの項目を戻さない
    save_refresh_token(path, config, new_refresh, at)
    print(f"注文の検索を確かめました（直近 1 日の新しい注文 {len(orders)} 件）。")
    print(f"{path} の refresh_token を入れ替えました。")
    if not config.get("public_key_file"):
        print("注意: 公開鍵認証の設定が無いので、12 時間で切れます（導入手順書の 4-1）。")
    elif not api.key_ok:
        print("注意: 公開鍵認証が通っていないので、12 時間で切れるおそれがあります。鍵とバージョンを確かめてください。")
    else:
        print(f"次は {(at + AUTH_PERIOD):%Y-%m-%d} までに認可し直してください。{AUTH_WARN_DAYS} 日前から Chatwork に知らせます。")


def auth_warning(config: dict, key_status: str, now: datetime) -> str:
    """止まる前に知らせること（1 日 1 回）。無ければ空。公開鍵認証を使わない設定では知らせない（12 時間で止まるため）。"""
    if not config.get("public_key_file"):
        return ""
    if key_status and key_status != KEY_OK:
        return (f"公開鍵認証が通っていません（{key_status}）。このままだと認可から 12 時間で止まります。"
                "ストアクリエイターPro の「暗号鍵管理」で鍵の期限とバージョンを確かめてください（導入手順書の 4-1）。")
    how = "サーバーで rakuten_order_update.exe --yahoo-auth を動かし、認可し直してください（導入手順書の 4-1）。"
    try:
        limit = datetime.strptime(str(config.get("authorized_at") or ""), "%Y-%m-%d %H:%M:%S") + AUTH_PERIOD
    except ValueError:
        return "認可した日の記録が無いため、期限の前に知らせられません。" + how
    days = (limit.date() - now.date()).days
    if days > AUTH_WARN_DAYS:
        return ""
    return f"Yahoo の認可の期限まで残り {max(days, 0)} 日です（{limit:%Y-%m-%d %H:%M}）。{how}"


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
                     ship_company: str = "", invoices: tuple[str, ...] = (), notes: str | None = None) -> str:
    if len(invoices) > 2:
        raise ValueError("Yahoo に送れる伝票番号は 2 つまで")
    if notes is not None and notes_too_long(notes):
        raise ValueError(f"Yahoo の社内メモは {NOTES_MAX_BYTES} バイトまで")
    req = ET.Element("Req")
    target = _sub(req, "Target")
    _sub(target, "OrderId", order_id)
    order = _sub(req, "Order")
    if store_status is not None:
        _sub(order, "StoreStatus", store_status)
    if notes is not None:
        _sub(order, "Notes", notes)
        if not (ship_company or invoices or ship_date):
            _sub(req, "SellerId", seller_id)
            return _xml(req)
    ship = _sub(order, "Ship")
    if ship_company:
        _sub(ship, "ShipCompanyCode", ship_company)
    for i, number in enumerate(invoices, start=1):
        _sub(ship, f"ShipInvoiceNumber{i}", number)
    if ship_date:
        _sub(ship, "ShipDate", ship_date.strftime("%Y%m%d"))
    _sub(req, "SellerId", seller_id)
    return _xml(req)


def notes_too_long(notes: str) -> bool:
    return len(notes.encode("utf-8")) > NOTES_MAX_BYTES


def build_info_xml(seller_id: str, order_id: str) -> str:
    req = ET.Element("Req")
    target = _sub(req, "Target")
    _sub(target, "OrderId", order_id)
    _sub(target, "Field", "OrderId,Notes")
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


def parse_notes(root: ET.Element, order_id: str) -> str | None:
    if (root.findtext(".//OrderId") or "").strip() != order_id:
        return None
    node = root.find(".//Notes")
    return None if node is None else (node.text or "")


def _int(text: str | None) -> int | None:
    text = (text or "").strip()
    return int(text) if text.isdigit() else None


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
            ship_status=_int(info.findtext("ShipStatus")),
        ))
    return orders
