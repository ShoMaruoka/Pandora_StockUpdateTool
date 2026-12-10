"""メルカリ出荷通知の判定の規則。外部に接続しない。

仕様: docs/メルカリ出荷通知_仕様.md「送らない送り状」「メルカリの注文の特定」「メルカリの注文の状態」
「荷物に入れる商品」「送る手順」

メルカリの注文（get_order の戻り値）は mercari_orders で次の形にそろえてから渡す:
    {"id": str, "status": str, "products": [{"productId", "variantId", "skuCode", "unshipped", "method"}]}
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ship_rules import (
    NOT_SENDABLE_CARRIERS,
    REASON_NO_CARRIER,
    REASON_NO_SHIP_DATE,
    REASON_NO_TRACKING,
    STATE_CANCELLED,
    STATE_ERROR,  # noqa: F401  本体がここから読む
    STATE_SECOND_BOX,
    STATE_SENT,
    normalize_tracking,
)

ORDER_PREFIX = "order_"
KEY_LENGTH = 10  # 基幹の客先注文番号に入っているメルカリ注文番号の桁数
IDEMPOTENCY_PREFIX = "pandora-t940-"

SAGAWA, YAMATO = 2, 3
FIXED_LENGTH_CARRIERS = {SAGAWA: 12, YAMATO: 12}  # 送り状番号の桁数が決まっている運送便
SHIPPING_METHOD_OWN = "UNDECIDED"  # ショップが配送方法を選ぶ（佐川・ヤマトなどの自社手配）

STATUS_TO_SEND = "WAITING_FOR_SHIPPING"
STATUS_SHIPPED = frozenset({"COMPLETING", "COMPLETED"})
STATUS_CANCELLED = frozenset({"CANCELING", "CANCELED"})
STATUS_TO_WAIT = frozenset({"WAITING_FOR_PAYMENT", "CREATING"})

ACTION_SEND = "send"  # 荷物を作る（または作った荷物の続き）→ 送り状番号 → 発送完了
ACTION_RECORD = "record"  # 送らずに記録し、次の回から対象にしない
ACTION_WAIT = "wait"  # 記録もせず、次の回にもう一度読む
ACTION_SKIP = "skip"  # 送らない。記録もしない（基幹やメルカリ側で直れば次の回に送る）

STATE_CREATED = "荷物を作った"
STATE_MERCARI_SHIPPED = "メルカリ側で発送済み"
FINISHED_STATES = frozenset({STATE_SENT, STATE_MERCARI_SHIPPED, STATE_CANCELLED, STATE_SECOND_BOX})

REASON_BAD_ORDER = "客先注文番号の形の誤り"
REASON_BAD_TRACKING = "送り状番号の形の誤り"
REASON_ORDER_UNKNOWN = "メルカリの注文が特定できない"
REASON_UNKNOWN_STATUS = "メルカリの注文の状態が想定外"
REASON_SHIPPING_METHOD = "配送方法がそろわない、または自社手配でない商品がある"
REASON_NO_ITEMS = "未発送の商品が無く、続きの荷物も決まらない"
REASON_MIXED = "自社倉庫と直送が混在する注文"


@dataclass
class Judgement:
    """送り状1件の判定。reason が None なら送れる。"""

    t940_id: int
    order_no: object
    reason: str | None
    order_key: str = ""  # 客先注文番号から取った、メルカリ注文番号の先頭 10 文字
    tw230_code: str = ""  # TW230 の注文番号（全桁）。無ければ空
    tracking: str = ""
    row: dict = field(default_factory=dict, repr=False)


@dataclass
class Decision:
    """送り状1件の扱い。"""

    judgement: Judgement
    action: str
    order_id: str = ""  # メルカリの注文番号
    state: str | None = None  # 記録するときの状態
    reason: str | None = None
    notify: bool = False
    products: list = field(default_factory=list)  # createOrderShipping の products
    shipping_id: str = ""  # 作ってある荷物の続きから送るとき
    skus: str = ""  # 記録に残す商品（<skuCode>:<数量> を ; でつなぐ）

    @property
    def t940_id(self) -> int:
        return self.judgement.t940_id


def judge(row: dict) -> Judgement:
    """T940運送便伝票 の1行（受注の客先注文番号、TW230 の注文番号、運送便名を含む）を判定する。"""
    result = Judgement(t940_id=row["id"], order_no=row.get("order_no"), reason=None, row=row)
    result.tw230_code = str(row.get("tw230_code") or "").strip()
    customer_no = str(row.get("customer_no") or "").strip()
    key = customer_no[len(ORDER_PREFIX):] if customer_no.startswith(ORDER_PREFIX) else ""
    if not key:
        result.reason = REASON_BAD_ORDER
        return result
    result.order_key = key
    if row.get("ship_date") is None:
        result.reason = REASON_NO_SHIP_DATE
        return result
    result.tracking = normalize_tracking(row.get("tracking"))
    if not result.tracking:
        result.reason = REASON_NO_TRACKING
        return result
    carrier = row.get("carrier_cd")
    if carrier is None or int(carrier) in NOT_SENDABLE_CARRIERS:
        result.reason = REASON_NO_CARRIER
        return result
    if not tracking_ok(result.tracking, int(carrier)):
        result.reason = REASON_BAD_TRACKING
    return result


def tracking_ok(tracking: str, carrier_cd: int) -> bool:
    """半角数字だけで、桁の決まった運送便なら桁が合うか。メルカリは形を確かめないので、こちらで確かめる。"""
    if not tracking.isascii() or not tracking.isdigit():
        return False
    length = FIXED_LENGTH_CARRIERS.get(carrier_cd)
    return length is None or len(tracking) == length


def resolve_order_id(judgement: Judgement, waiting_ids) -> tuple[str, str | None]:
    """メルカリの注文番号を決める。TW230 の全桁を優先し、無ければ発送待ちの一覧から前方一致で 1 件に決める。"""
    if judgement.tw230_code:
        return judgement.tw230_code, None
    matches = sorted({str(i) for i in waiting_ids or () if str(i).startswith(judgement.order_key)})
    if len(matches) == 1:
        return matches[0], None
    detail = "発送待ちの一覧に無い" if not matches else f"発送待ちの一覧に {len(matches)} 件当たる"
    return "", f"{REASON_ORDER_UNKNOWN}（{detail}）"


def idempotency_key(t940_id) -> str:
    """荷物を作るときのキー。同じ送り状は何度送っても同じキーになり、荷物が二重にならない。"""
    return f"{IDEMPOTENCY_PREFIX}{int(t940_id)}"


def unshipped_products(order: dict) -> list[dict]:
    """未発送の商品（unshipped が 1 以上）。"""
    return [p for p in order.get("products") or [] if int(p.get("unshipped") or 0) >= 1]


def shipping_products(products: list[dict]) -> list[dict]:
    """createOrderShipping の products の形にする。"""
    return [{"productId": p["productId"], "variantId": p["variantId"], "quantity": int(p["unshipped"])} for p in products]


def needs_shippings(order: dict | None, judgements: list[Judgement], resumes: dict, already_sent: bool) -> bool:
    """続きの荷物を探すために、orderShippings を読む必要があるか。

    発送待ちなのに未発送の商品が無く、記録にも作った荷物が無いときだけ読む
    （荷物を作った応答を受け取れずに止まった回の続き）。
    """
    if not order or order.get("status") != STATUS_TO_SEND or already_sent or not judgements:
        return False
    first = min(judgements, key=lambda j: j.t940_id)
    return first.t940_id not in resumes and not unshipped_products(order)


def decide_order(order: dict | None, order_id: str, judgements: list[Judgement], *, already_sent: bool = False,
                 resumes: dict | None = None, created_shippings: list | None = None) -> list[Decision]:
    """1つのメルカリの注文の、送り状ごとの扱いを決める。

    judgements: 同じ注文の、送れる送り状。
    already_sent: この注文に、このツールが前の回までに荷物を作ったか送ったか。
    resumes: T940 の ID → 前の回に作った荷物の ID（記録が「荷物を作った」）。
    created_shippings: orderShippings で読んだ、状態が CREATED の荷物の ID（needs_shippings が True のときだけ）。
    """
    if any(j.reason is not None for j in judgements):
        raise ValueError("送れない送り状が混ざっています")
    resumes = resumes or {}
    ordered = sorted(judgements, key=lambda j: j.t940_id)
    if not ordered:
        return []

    def all_of(action, **kwargs) -> list[Decision]:
        return [Decision(j, action, order_id=order_id, **kwargs) for j in ordered]

    if order is None:
        return all_of(ACTION_SKIP, reason=f"{REASON_ORDER_UNKNOWN}（メルカリに注文が無い）", notify=True)
    status = str(order.get("status") or "")
    if status in STATUS_CANCELLED:
        return all_of(ACTION_RECORD, state=STATE_CANCELLED, notify=True)
    if status in STATUS_SHIPPED:
        if already_sent:
            return all_of(ACTION_RECORD, state=STATE_SECOND_BOX)
        first, rest = ordered[0], ordered[1:]
        return [Decision(first, ACTION_RECORD, order_id=order_id, state=STATE_MERCARI_SHIPPED)] + [
            Decision(j, ACTION_RECORD, order_id=order_id, state=STATE_SECOND_BOX) for j in rest]
    if status in STATUS_TO_WAIT:
        return all_of(ACTION_WAIT)
    if status != STATUS_TO_SEND:
        return all_of(ACTION_SKIP, reason=f"{REASON_UNKNOWN_STATUS}（{status}）", notify=True)
    if already_sent:
        return all_of(ACTION_RECORD, state=STATE_SECOND_BOX)

    first, rest = ordered[0], ordered[1:]
    first_decision = _first_box(order, order_id, first, resumes, created_shippings)
    if first_decision.action != ACTION_SEND:
        return [first_decision] + [Decision(j, first_decision.action, order_id=order_id, reason=first_decision.reason,
                                            notify=first_decision.notify) for j in rest]
    return [first_decision] + [Decision(j, ACTION_RECORD, order_id=order_id, state=STATE_SECOND_BOX) for j in rest]


def _first_box(order: dict, order_id: str, first: Judgement, resumes: dict, created_shippings) -> Decision:
    if first.t940_id in resumes:
        return Decision(first, ACTION_SEND, order_id=order_id, shipping_id=str(resumes[first.t940_id]))
    products = unshipped_products(order)
    if not products:
        created = list(created_shippings or [])
        if len(created) == 1:
            return Decision(first, ACTION_SEND, order_id=order_id, shipping_id=str(created[0]))
        return Decision(first, ACTION_SKIP, order_id=order_id, reason=REASON_NO_ITEMS, notify=True)
    methods = {str(p.get("method") or "") for p in products}
    if methods != {SHIPPING_METHOD_OWN}:
        return Decision(first, ACTION_SKIP, order_id=order_id,
                        reason=f"{REASON_SHIPPING_METHOD}（{'・'.join(sorted(methods))}）", notify=True)
    return Decision(first, ACTION_SEND, order_id=order_id, products=shipping_products(products),
                    skus=";".join(f"{p.get('skuCode', '')}:{int(p['unshipped'])}" for p in products))


def mixed_decisions(judgements: list[Judgement], order_id: str) -> list[Decision]:
    """自社倉庫と直送が混在する注文は送らない（直近 90 日で 0 件。人が管理画面で入力する）。"""
    return [Decision(j, ACTION_SKIP, order_id=order_id, reason=REASON_MIXED, notify=True)
            for j in sorted(judgements, key=lambda j: j.t940_id)]
