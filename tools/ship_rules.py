"""Amazon 出荷通知の判定の規則。外部には接続しない。

仕様: docs/Amazon出荷通知_仕様.md
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone

JST = timezone(timedelta(hours=9))
ORDER_PREFIX = "a-"
ORDER_SHAPE = re.compile(r"^\d{3}-\d{7}-\d{7}$")
# 半角・全角の空白と、送り状番号に混ざりやすいハイフン類
SPACES = re.compile(r"\s+")
TRACKING_NOISE = re.compile(r"[\s\-‐－−ー]+")
# 送り状の出荷日が日付だけで、更新時間も別の日のときに使う時刻（日本時間）
DEFAULT_SHIP_TIME = time(17, 0)

REASON_BAD_ORDER = "注文番号の形の誤り"
REASON_NO_SHIP_DATE = "送り状の出荷日が空"
REASON_NO_TRACKING = "送り状番号が空"
REASON_NO_CARRIER = "送れない運送便"

# 運送便CD（T220運送便）→ Amazon の carrierCode と shippingMethod。
# carrierCode と、ヤマトの shippingMethod は、セラーセントラルの出荷通知画面の内部の値（2026-11-25 確認）。
# API で受け付けられなかったら、初回送信の結果に合わせてここだけを直す。
CARRIERS: dict[int, tuple[str, str | None]] = {
    2: ("Sagawa", "佐川急便"),
    3: ("Yamato", "TA-Q-BIN"),
    4: ("Yamato", "Nekopos"),
    7: ("Japan Post", None),
    8: ("Japan Post", "レターパック"),
    9: ("Seino", None),
    12: ("Japan Post", None),
}
# ネコポスは受注（T610受注.運送便CD）に 4 が入り、送り状（T940）は 3（ヤマト）になる（2026-11-25 確認）。
YAMATO, NEKOPOS = 3, 4
# 1 指定なし、10 店頭引取。荷物を運送便に渡していないので送らない。
NOT_SENDABLE_CARRIERS = frozenset({1, 10})


@dataclass
class Judgement:
    """送り状1件の判定。reason が None なら送れる。"""

    t940_id: int
    order_no: object
    reason: str | None
    amazon_order_id: str | None = None
    tracking: str = ""
    carrier: dict = field(default_factory=dict)
    row: dict = field(default_factory=dict, repr=False)


def parse_order_number(remark) -> str | None:
    """T610受注.備考 から Amazon の注文番号を取り出す。形が違えば None。"""
    if remark is None:
        return None
    text = SPACES.sub("", str(remark))
    if not text.startswith(ORDER_PREFIX):
        return None
    number = text[len(ORDER_PREFIX):]
    return number if ORDER_SHAPE.match(number) else None


def normalize_tracking(value) -> str:
    """送り状番号から空白とハイフンを除く。"""
    if value is None:
        return ""
    return TRACKING_NOISE.sub("", str(value))


def carrier_fields(carrier_cd, carrier_name, order_carrier_cd=None) -> dict | None:
    """運送便から packageDetail の carrierCode などを作る。送れない運送便は None。

    送り状がヤマトで、受注の運送便がネコポスなら、ネコポスとして送る。
    """
    if carrier_cd is None:
        return None
    code = int(carrier_cd)
    if code == YAMATO and order_carrier_cd is not None and int(order_carrier_cd) == NEKOPOS:
        code = NEKOPOS
    if code in NOT_SENDABLE_CARRIERS:
        return None
    if code in CARRIERS:
        carrier_code, method = CARRIERS[code]
        fields = {"carrierCode": carrier_code}
        if method:
            fields["shippingMethod"] = method
        return fields
    name = str(carrier_name or "").strip()
    if not name:
        return None
    return {"carrierCode": "Other", "carrierName": name, "shippingMethod": name}


def judge(row: dict) -> Judgement:
    """T940運送便伝票 の1行（受注の備考と運送便名を含む）を判定する。"""
    result = Judgement(t940_id=row["id"], order_no=row.get("order_no"), reason=None, row=row)
    result.amazon_order_id = parse_order_number(row.get("remark"))
    if result.amazon_order_id is None:
        result.reason = REASON_BAD_ORDER
        return result
    if row.get("ship_date") is None:
        result.reason = REASON_NO_SHIP_DATE
        return result
    result.tracking = normalize_tracking(row.get("tracking"))
    if not result.tracking:
        result.reason = REASON_NO_TRACKING
        return result
    carrier = carrier_fields(row.get("carrier_cd"), row.get("carrier_name"), row.get("order_carrier_cd"))
    if carrier is None:
        result.reason = REASON_NO_CARRIER
        return result
    result.carrier = carrier
    return result


def ship_datetime(ship_date: date, updated: datetime | None, ordered: datetime | None, now: datetime) -> str:
    """shipDate を ISO 8601（UTC）で返す。

    基幹の日時は日本時間（タイムゾーンなし）として扱う。更新時間が出荷日と同じ日ならその時刻、
    違えば出荷日の 17:00。注文日時より前、送る時点より後にはしない。
    """
    if isinstance(ship_date, datetime):  # 基幹の列が datetime 型でも日付として扱う
        ship_date = ship_date.date()
    if updated is not None and updated.date() == ship_date:
        value = _as_jst(updated)
    else:
        value = datetime.combine(ship_date, DEFAULT_SHIP_TIME, tzinfo=JST)
    if ordered is not None:
        value = max(value, _as_jst(ordered))
    value = min(value, _as_jst(now))
    return value.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_jst(value: datetime) -> datetime:
    return value.replace(tzinfo=JST) if value.tzinfo is None else value


# --- 注文の状態と、荷物に入れる明細（Task 2） ---

# order.fulfillment.fulfillmentStatus の値（Orders API v2026-01-01 の資料、2026-11-25 確認）
STATUS_TO_SEND = frozenset({"UNSHIPPED", "PARTIALLY_SHIPPED"})
STATUS_SHIPPED = "SHIPPED"
STATUS_CANCELLED = "CANCELLED"
STATUS_TO_WAIT = frozenset({"PENDING", "PENDING_AVAILABILITY"})

ACTION_SEND = "send"  # confirmShipment を呼ぶ
ACTION_RECORD = "record"  # 送らずに送り済みの記録へ書き、次の回から対象にしない
ACTION_WAIT = "wait"  # 記録もせず、次の回にもう一度読む
ACTION_SKIP = "skip"  # 送らない。記録もしない（基幹や Amazon 側で直れば次の回に送る）

STATE_SENT = "送れた"
STATE_ERROR = "エラー"
STATE_AMAZON_SHIPPED = "Amazon側で出荷済み"
STATE_CANCELLED = "キャンセル"
STATE_SECOND_BOX = "2箱目以降"

REASON_ORDER_NOT_FOUND = "注文番号の誤り（Amazon に注文が無い）"
REASON_NO_ITEMS = "Amazon の注文に未出荷の明細が無い"
REASON_UNKNOWN_STATUS = "Amazon の注文の状態が想定外"


@dataclass
class Decision:
    """送り状1件をどう扱うか。"""

    judgement: Judgement
    action: str
    state: str | None = None  # ACTION_RECORD のときの記録の状態
    reason: str | None = None  # ACTION_SKIP のときの理由
    notify: bool = False
    items: list = field(default_factory=list)  # ACTION_SEND のときの orderItems

    @property
    def t940_id(self) -> int:
        return self.judgement.t940_id


def remaining_items(order: dict) -> list[dict]:
    """明細ごとの「注文数 − 出荷済み数」。未出荷数が返っていればそれを上限にする。0 は入れない。"""
    items = []
    for item in order.get("orderItems") or []:
        fulfillment = item.get("fulfillment") or {}
        quantity = int(item.get("quantityOrdered") or 0) - int(fulfillment.get("quantityFulfilled") or 0)
        if fulfillment.get("quantityUnfulfilled") is not None:
            quantity = min(quantity, int(fulfillment["quantityUnfulfilled"]))
        if quantity > 0:
            items.append({"orderItemId": str(item["orderItemId"]), "quantity": quantity})
    return items


def decide_order(order: dict | None, judgements: list[Judgement], already_sent: bool = False) -> list[Decision]:
    """出荷元が1つの注文について、送れる送り状ごとの扱いを決める。

    order は getOrder の order 部分（404 のときは None）。already_sent は、この注文の送り状を
    前の回までに送ったか。
    """
    if any(j.reason is not None for j in judgements):
        raise ValueError("送れない送り状が混ざっています")
    ordered = sorted(judgements, key=lambda j: j.t940_id)
    if order is not None and already_sent:
        return [Decision(j, ACTION_RECORD, state=STATE_SECOND_BOX) for j in ordered]
    settled = _status_decisions(order, ordered)
    if settled is not None:
        return settled
    items = remaining_items(order)
    if not items:
        return [Decision(j, ACTION_SKIP, reason=REASON_NO_ITEMS, notify=True) for j in ordered]
    first, rest = ordered[0], ordered[1:]
    return [Decision(first, ACTION_SEND, items=items)] + [Decision(j, ACTION_RECORD, state=STATE_SECOND_BOX) for j in rest]


def _status_decisions(order: dict | None, ordered: list[Judgement]) -> list[Decision] | None:
    """注文の状態だけで扱いが決まるときの判定。送る状態（未出荷、一部出荷）なら None。"""
    if order is None:
        return [Decision(j, ACTION_SKIP, reason=REASON_ORDER_NOT_FOUND, notify=True) for j in ordered]
    status = (order.get("fulfillment") or {}).get("fulfillmentStatus")
    if status == STATUS_SHIPPED:
        return [Decision(j, ACTION_RECORD, state=STATE_AMAZON_SHIPPED) for j in ordered]
    if status == STATUS_CANCELLED:
        return [Decision(j, ACTION_RECORD, state=STATE_CANCELLED, notify=True) for j in ordered]
    if status in STATUS_TO_WAIT:
        return [Decision(j, ACTION_WAIT) for j in ordered]
    if status not in STATUS_TO_SEND:
        reason = f"{REASON_UNKNOWN_STATUS}（{status}）"
        return [Decision(j, ACTION_SKIP, reason=reason, notify=True) for j in ordered]
    return None


# --- 自社倉庫と直送が混在する注文（Task 3） ---

REASON_MIXED_ITEMS = "混在の注文で明細が決まらない"
# 1つの Amazon 明細を基幹の数量そのままで送れる出品者SKU の形（6桁、6桁-枝番）。
# 入数違い（x6 など）と見積SKU は、基幹の数量の単位と合うか分からないので送らない。
SAME_UNIT_OPERATIONS = frozenset({"direct"})


@dataclass
class BaseLine:
    """出荷元ごとの基幹の明細（倉庫は T820引当、直送は T621発注明細）。"""

    line_no: int
    product_cd: str | None
    webcd: str | None
    quantity: int


def package_source(row: dict, warehouse_codes) -> tuple | None:
    """送り状の出荷元。区分が倉庫CD なら倉庫、区分が空で仕入先CD があれば直送。"""
    kubun, supplier = row.get("kubun"), row.get("supplier_cd")
    if kubun is not None and str(kubun).strip() != "":
        return ("warehouse", int(kubun)) if int(kubun) in warehouse_codes else None
    if supplier is not None and str(supplier).strip() != "":
        return ("direct", int(supplier))
    return None


def planned_sources(warehouse_quantities: dict, direct_suppliers) -> set:
    """引当（倉庫CD → 数量）と、直送の発注の仕入先から、注文が予定している出荷元を数える。"""
    sources = {("warehouse", int(code)) for code, quantity in warehouse_quantities.items() if int(quantity or 0) >= 1}
    sources |= {("direct", int(code)) for code in direct_suppliers}
    return sources


def is_mixed(sources: set) -> bool:
    """出荷元ごとに明細を分ける注文か。直送を含み、出荷元が2つ以上のときだけ。

    自社倉庫だけの注文は、倉庫が2か所でも分けない。1箱目に Amazon の明細をすべて付ける
    （既存の運用と同じ結果。入数違いの SKU や、1明細が倉庫に分かれる注文でも送れる。2026-11-25 決定）。
    """
    return len(sources) > 1 and any(kind == "direct" for kind, _ in sources)


def mixed_items(order: dict, lines: list[BaseLine]) -> tuple[list[dict], str | None]:
    """出荷元の基幹の明細から、荷物に入れる Amazon の明細を作る。決まらなければ ([], 理由)。"""
    from engine import parse_sku  # 在庫更新と同じ SKU の解釈

    remaining = {item["orderItemId"]: item["quantity"] for item in remaining_items(order)}
    by_webcd = defaultdict(list)
    for item in order.get("orderItems") or []:
        parsed = parse_sku(str((item.get("product") or {}).get("sellerSku") or ""))
        if parsed.webcd:
            by_webcd[parsed.webcd].append((str(item["orderItemId"]), parsed.operation))
    totals: dict[str, int] = {}
    for line in lines:
        if not line.product_cd or int(line.quantity or 0) <= 0:
            continue  # 値引きなど商品の無い行、出荷数量 0 の行
        if not line.webcd:
            return [], f"WebCD が無い商品（{line.product_cd}）"
        matches = by_webcd.get(str(line.webcd), [])
        if len(matches) != 1:
            return [], f"WebCD {line.webcd} に当たる Amazon の明細が{'無い' if not matches else '複数ある'}"
        item_id, operation = matches[0]
        if operation not in SAME_UNIT_OPERATIONS:
            return [], f"WebCD {line.webcd} の出品者SKU は数量の単位が基幹と違う可能性がある"
        totals[item_id] = totals.get(item_id, 0) + int(line.quantity)
    if not totals:
        return [], "送る明細が無い"
    for item_id, quantity in totals.items():
        if quantity > remaining.get(item_id, 0):
            return [], f"数量が Amazon の未出荷数を超える（{item_id}）"
    return [{"orderItemId": item_id, "quantity": quantity} for item_id, quantity in totals.items()], None


def decide_mixed_order(order: dict | None, judgements: list[Judgement], lines_by_source: dict, warehouse_codes,
                       sent_sources: set | None = None) -> list[Decision]:
    """出荷元が2つ以上の注文。送り状ごとに、その出荷元の明細だけを付ける。

    1つの出荷元でも明細が決まらなければ、その回は注文ごと送らずに通知する。
    sent_sources は、前の回までに送った出荷元。
    """
    if any(j.reason is not None for j in judgements):
        raise ValueError("送れない送り状が混ざっています")
    sent_sources = sent_sources or set()
    ordered = sorted(judgements, key=lambda j: j.t940_id)
    sources = {j.t940_id: package_source(j.row, warehouse_codes) for j in ordered}
    settled = _status_decisions(order, ordered)
    if settled is not None:
        for decision in settled:
            if decision.state == STATE_AMAZON_SHIPPED and sources[decision.t940_id] in sent_sources:
                decision.state = STATE_SECOND_BOX
        return settled

    def skip_all(reason: str) -> list[Decision]:
        return [Decision(j, ACTION_SKIP, reason=f"{REASON_MIXED_ITEMS}: {reason}", notify=True) for j in ordered]

    decisions, firsts, totals = [], {}, {}
    for j in ordered:
        source = sources[j.t940_id]
        if source is None or source not in lines_by_source:
            return skip_all(f"送り状 {j.t940_id} の出荷元が決まらない")
        if source in sent_sources or source in firsts:
            decisions.append(Decision(j, ACTION_RECORD, state=STATE_SECOND_BOX))
            continue
        items, reason = mixed_items(order, lines_by_source[source])
        if reason:
            return skip_all(reason)
        firsts[source] = j
        decisions.append(Decision(j, ACTION_SEND, items=items))
        for item in items:
            totals[item["orderItemId"]] = totals.get(item["orderItemId"], 0) + item["quantity"]
    remaining = {item["orderItemId"]: item["quantity"] for item in remaining_items(order)}
    if any(quantity > remaining.get(item_id, 0) for item_id, quantity in totals.items()):
        return skip_all("出荷元を合わせた数量が Amazon の未出荷数を超える")
    return decisions
