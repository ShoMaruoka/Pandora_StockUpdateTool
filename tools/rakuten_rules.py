"""楽天・Yahoo 注文更新の判定の規則。外部には接続しない。

仕様: docs/楽天注文更新_仕様.md「対象の注文」「④ の規則」「Yahoo の自動での条件」「二重送信の防ぎ方」
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

# 楽天のステータス
PROGRESS_WAIT_CONFIRM = 100  # 注文確認待ち
PROGRESS_WAIT_SHIP = 300  # 発送待ち

# ② (b) の目印。担当者が発注の準備ができた注文に手で入れる
READY_MARK = "■"
# ② で今のひとことメモから消す文字（今のツールと同じ）
MEMO_REMOVE = ("納期未回答",)
# 今のツールの moji_check と同じ置き換え
MEMO_REPLACE = (("Ⅰ", "1"), ("Ⅱ", "2"), ("Ⅲ", "3"), ("ⅰ", "1"), ("ⅱ", "2"), ("ⅲ", "3"))

# 【済】にしない配送会社（その他）と運送便フラグ
CARRIER_OTHER = "1000"
FLAG_NEKOPOS = 1

# サブステータスの行き先
SUB_DONE = "done"  # 送り状番号反映【済】
SUB_TODO = "todo"  # 送り状番号反映【未】

# 受注日の照合: RMS の注文日の何日前からを同じ注文とみなすか
ORDER_DATE_BEFORE_DAYS = 3

# Yahoo
YAHOO_KEEP_CARRIERS = frozenset({"1001", "1002", "1006", "1004"})  # ヤマト・佐川・福山・西濃
YAHOO_OTHER_CARRIER = "1000"
YAHOO_MAX_INVOICES = 2  # ShipInvoiceNumber1・2
YAHOO_STATUS_SHIP_WAIT = 5  # ストアステータス 5 発送待ち
YAHOO_SHIP_STATUS_PROCESSING = 2  # 出荷ステータス 2 出荷処理中

ERROR_LIMIT = 20
# ひとことメモにこのどれかがあれば、【済】に当たる注文でも【未】のままにする（2026-12-15 丸岡さん）
HOLD_MARKS = ("Msg", "※")


@dataclass(frozen=True)
class Slip:
    """基幹の送り状 1 件（TT400運送便番号取得 の 1 行）。"""

    tracking: str
    carrier: str  # 楽天配送会社CD
    ship_date: date | None
    flag: int = 0  # 運送便フラグ

    @property
    def key(self) -> str:
        return normalize_tracking(self.tracking)


@dataclass
class ShipDecision:
    send: list[Slip] = field(default_factory=list)
    substatus: str | None = None  # SUB_DONE / SUB_TODO / None（変えない）
    changed: bool = False  # 送った後に伝票番号が変わった


@dataclass(frozen=True)
class YahooInfoChange:
    ship_date: str  # YYYYMMDD
    store_status: int | None
    ship_status_change: bool


def normalize_tracking(value) -> str:
    return "".join(str(value or "").split())


# ---- ② 受注情報反映（楽天） ----

def is_info_target(progress: int, substatus_id, memo: str | None) -> bool:
    """② の対象か。(a) 100・サブステータスなし (b) 300・サブステータスなし・ひとことメモに「■」。"""
    if substatus_id not in (None, "", 0):
        return False
    if progress == PROGRESS_WAIT_CONFIRM:
        return True
    if progress == PROGRESS_WAIT_SHIP:
        return READY_MARK in (memo or "")
    return False


def build_memo(kikan_memo: str, current_memo: str | None) -> str:
    """ひとことメモ = 基幹のメモ ＋ 半角空白 ＋ 今のメモ（「納期未回答」を消す）。"""
    current = current_memo or ""
    for word in MEMO_REMOVE:
        current = current.replace(word, "")
    memo = f"{kikan_memo} {current}"
    for old, new in MEMO_REPLACE:
        memo = memo.replace(old, new)
    return memo


RMS_MEMO_MAX = 1000  # updateOrderMemo の memo は全角・半角にかかわらず 1,000 文字以下（2026-12-15 資料で確認）
MEMO_JOIN = "　"  # 注残警告のメモを足すときの区切り（全角空白）


def clean_memo(text: str) -> str:
    """RMS が断る機種依存文字のうち、今のツールと同じものを置き換える。"""
    for old, new in MEMO_REPLACE:
        text = text.replace(old, new)
    return text


def append_memo(current: str | None, add: str) -> str | None:
    """注残警告のメモを今のひとことメモの後ろに足す（No.51。docs/注残警告_RMSメモ_仕様.md）。

    もう今のメモの最後に同じメモがあれば今のメモのまま（やり直しで二重に足さない）。
    1,000 文字を超えるなら None（送らない）。"""
    current = (current or "").rstrip()
    add = clean_memo((add or "").strip())
    if not add:
        return current
    if current.endswith(add):
        return current
    memo = f"{current}{MEMO_JOIN}{add}" if current else add
    if len(memo) > RMS_MEMO_MAX:
        return None
    return memo


def ship_dates(kikan_ship) -> list[date]:
    """TT403 の出荷日（受注ごとの日時を全角空白でつないだもの）の日付をすべて。読めないものは飛ばす。"""
    days = []
    for part in str(kikan_ship or "").split("　"):
        part = part.strip()
        if not part:
            continue
        try:
            days.append(datetime.strptime(part[:10], "%Y-%m-%d").date())
        except ValueError:
            continue
    return days


def first_ship_date(kikan_ship) -> date | None:
    """TT403 の出荷日の最初の日付。"""
    text = str(kikan_ship or "").strip()
    if not text:
        return None
    first = text.split("　")[0].strip()
    if not first:
        return None
    try:
        return datetime.strptime(first[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def info_shipping_date(rms_shipping_date: str | None, kikan_ship) -> str | None:
    """RMS の発送日が空のときだけ、基幹の出荷日を YYYY-MM-DD で返す。"""
    if str(rms_shipping_date or "").strip():
        return None
    day = first_ship_date(kikan_ship)
    return day.isoformat() if day else None


# ---- ④ サンクス【未】の振り分け・① 運送便番号反映（楽天） ----

def ship_done(slips: list[Slip], *, multi_warehouse: bool) -> bool:
    """【済】にできるか。送り状が 1 件・その他でない・運送便フラグが 1 でない・複数倉庫でない。"""
    if len(slips) != 1 or multi_warehouse:
        return False
    only = slips[0]
    return str(only.carrier).strip() != CARRIER_OTHER and int(only.flag or 0) != FLAG_NEKOPOS


def _unsent(slips: list[Slip], sent: set[str]) -> list[Slip]:
    return [s for s in slips if s.key not in sent]


def decide_thanks(slips: list[Slip], today: date, *, multi_warehouse: bool, sent: set[str],
                  shipping_today: bool = False) -> ShipDecision:
    """④（2026-12-15 丸岡さん）:
    - 出荷日が今日で、送り状番号が入っている → 送り状を送り【済】（例外は【未】）
    - 出荷日が今日で、送り状番号が入っていない → 送らずに【未】
    - それ以外 → 何もしない（サンクス【未】のまま）
    slips は送り状番号の入ったものだけ。shipping_today は基幹の受注の出荷日が今日か。
    """
    if any(s.ship_date == today for s in slips):
        substatus = SUB_DONE if ship_done(slips, multi_warehouse=multi_warehouse) else SUB_TODO
        return ShipDecision(send=_unsent(slips, sent), substatus=substatus)
    if shipping_today:
        return ShipDecision(send=[], substatus=SUB_TODO)
    return ShipDecision()


def decide_ship(slips: list[Slip], *, multi_warehouse: bool, sent: set[str]) -> ShipDecision:
    """①: 送り状があれば送る。【済】にできれば【済】、例外は【未】のまま。"""
    if not slips:
        return ShipDecision()
    current = {s.key for s in slips}
    if sent and not sent <= current:
        return ShipDecision(changed=True)
    send = _unsent(slips, sent)
    done = ship_done(slips, multi_warehouse=multi_warehouse)
    if send:
        return ShipDecision(send=send, substatus=SUB_DONE if done else SUB_TODO)
    # 全部送ってある。【済】にできるなら【済】にし、できなければ何もしない（検索の条件がすでに【未】）
    return ShipDecision(substatus=SUB_DONE if done else None)


def order_dates_ok(order_dates: list[date], rms_order_date: date, today: date) -> bool:
    """基幹の受注日がすべて、RMS の注文日の数日前〜今日にあるか。古い受注が混ざれば False。"""
    if not order_dates:
        return False
    start = rms_order_date - timedelta(days=ORDER_DATE_BEFORE_DAYS)
    return all(start <= d <= today for d in order_dates)


# ---- Yahoo ----

def yahoo_carrier(code) -> str:
    text = str(code or "").strip()
    return text if text in YAHOO_KEEP_CARRIERS else YAHOO_OTHER_CARRIER


def yahoo_invoices(slips: list[Slip]) -> tuple[list[Slip], list[Slip]]:
    """送る送り状（1 件目と同じ配送会社で 2 件まで）と、送らずに知らせる残り。"""
    if not slips:
        return [], []
    carrier = yahoo_carrier(slips[0].carrier)
    send, rest = [], []
    for s in slips:
        if len(send) < YAHOO_MAX_INVOICES and yahoo_carrier(s.carrier) == carrier:
            send.append(s)
        else:
            rest.append(s)
    return send, rest


def yahoo_info_change(ship_date: date | None, today: date) -> YahooInfoChange | None:
    """Yahoo ②: 出荷日を入れる。今日ならストアステータス 5 と出荷ステータス 2。"""
    if ship_date is None:
        return None
    is_today = ship_date == today
    return YahooInfoChange(
        ship_date=ship_date.strftime("%Y%m%d"),
        store_status=YAHOO_STATUS_SHIP_WAIT if is_today else None,
        ship_status_change=is_today,
    )


def memo_holds(memo: str | None) -> bool:
    """ひとことメモに「Msg」か「※」がある（人が確かめてから【済】にする注文）。"""
    text = memo or ""
    return any(mark in text for mark in HOLD_MARKS)


def too_many_errors(count: int) -> bool:
    return count > ERROR_LIMIT
