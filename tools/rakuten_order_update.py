"""楽天・Yahoo 注文更新。今は担当者が RakutenOrderUP で押している ②・① と、手作業の ④ を自動で回す。

    py -3 tools/rakuten_order_update.py                          全店舗（楽天 3 店舗＋Yahoo）を順に回す
    py -3 tools/rakuten_order_update.py --store pandora          1 店舗だけ
    py -3 tools/rakuten_order_update.py --only ship              1 つの処理だけ（info / thanks / ship）
    py -3 tools/rakuten_order_update.py --dry-run                読むだけ。送る予定を監査 CSV と画面に出す
    py -3 tools/rakuten_order_update.py --order 210619-20261215-0300827268   1 注文だけ
    py -3 tools/rakuten_order_update.py --only memo              注残警告のメモを RMS に送るだけ（5 分ごとのタスク）
    py -3 tools/rakuten_order_update.py --yahoo-auth             Yahoo を認可し直す（4 週間ごとに人が動かす。ほかの引数は付けない）

仕様: docs/楽天注文更新_仕様.md、実装計画: docs/楽天注文更新_実装計画.md
注残警告のメモ（No.51）: docs/注残警告_RMSメモ_仕様.md、docs/注残警告_RMSメモ_実装計画.md
"""
from __future__ import annotations

import csv
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from rakuten_order_notify import StoreResult  # noqa: E402
from rakuten_rules import (  # noqa: E402
    CARRIER_OTHER,
    DIRECT_OTHER,
    DIRECT_WAITING,
    FLAG_NEKOPOS,
    MOVE_DATE,
    MOVE_MAKER,
    MOVE_SHIP,
    MOVE_THANKS,
    PLACE_MAKER,
    PLACE_THANKS,
    PLACE_WAIT,
    PROGRESS_WAIT_CONFIRM,
    PROGRESS_WAIT_SHIP,
    RMS_MEMO_MAX,
    SUB_DONE,
    SUB_TODO,
    Slip,
    YAHOO_SHIP_STATUS_READY,
    YAHOO_STATUS_MAKER,
    YAHOO_STATUS_SHIP_WAIT,
    YAHOO_STATUS_START,
    append_memo,
    build_memo,
    clean_memo,
    decide_ship,
    decide_thanks,
    direct_move,
    direct_state,
    fill_ship_date,
    first_ship_date,
    foreign_numbers,
    info_shipping_date,
    is_info_target,
    late_shipping_date,
    ship_dates,
    memo_holds,
    order_dates_ok,
    remove_waiting,
    ship_done,
    too_many_errors,
    yahoo_carrier,
    yahoo_info_change,
    yahoo_invoices,
)
from rakuten_stores import ALL_STORES, customer_order_no, get_store  # noqa: E402
from yahoo_orders import notes_too_long  # noqa: E402
from secrets_dir import app_root  # noqa: E402

ROOT = app_root()
STEPS = ("info", "thanks", "direct", "ship")  # direct は ⑤ メーカー直送の振り分け（No.67）
STEP_NOTES = "notes"  # Yahoo の社内メモ（No.67）
STEP_MEMO = "memo"  # 注残警告のメモを RMS のひとことメモに書き足す（No.51）。通常の回は ② の前、--only memo は 5 分ごと
LOOKBACK = timedelta(days=30)
DIRECT_LOOKBACK = timedelta(days=60)  # 直送は受注から出荷まで長いものがある（No.67）
LOCK_STALE = timedelta(minutes=70)  # タスクの「停止するまでの時間」1 時間より少し長く
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

RECORD_COLUMNS = ["処理", "注文番号", "客先注文番号", "送り状番号", "状態", "理由", "日時"]
AUDIT_COLUMNS = ["処理", "注文番号", "客先注文番号", "扱い", "メモ", "発送日", "送り状", "配送会社", "サブステータス", "理由"]
STATE_DONE = "済"
STATE_ERROR = "エラー"
STATE_NOTICED = "通知済み"

# 記録の「処理」の値。② は API ごとに記録し、途中で止まっても同じものを二度送らない
K_MEMO, K_SHIPDATE, K_INFO, K_SLIP, K_YINFO, K_NOTICE = "memo", "shipdate", "info", "slip", "yahoo_info", "notice"
K_MOVE = "move"  # ⑤ の移動。「送り状番号」の列に移動先を書き、同じ移動先へは 1 回だけ（No.67）
K_NOTES = "notes"  # Yahoo の社内メモ。基幹のメモを足した・「納期未回答」を消した、を 1 回ずつ
FOREIGN_REASON = "管理画面に、販売管理に無い送り状番号が入っている"


# ---- 記録 ----

class Records:
    """店舗ごとの sent.csv。dry-run では書かずに、その回の中でだけ覚える。"""

    def __init__(self, path: Path, *, dry_run: bool):
        from ship_sent import load_records

        self.path = path
        self.dry_run = dry_run
        self.rows = load_records(path)

    def _match(self, kind, order, tracking=None, state=STATE_DONE):
        for r in self.rows:
            if r.get("処理") == kind and r.get("注文番号") == order and r.get("状態") == state:
                if tracking is None or r.get("送り状番号") == tracking:
                    return True
        return False

    def has(self, kind: str, order: str, tracking: str | None = None) -> bool:
        return self._match(kind, order, tracking)

    def slips(self, order: str) -> set[str]:
        return {r.get("送り状番号", "") for r in self.rows
                if r.get("処理") == K_SLIP and r.get("注文番号") == order and r.get("状態") == STATE_DONE}

    def noticed(self, order: str, reason: str) -> bool:
        return self._match(K_NOTICE, order, reason, STATE_NOTICED)

    def errored(self, kind: str, order: str) -> bool:
        return self._match(kind, order, None, STATE_ERROR)

    def add(self, kind: str, order: str, customer_no: str, *, tracking: str = "", state: str = STATE_DONE,
            reason: str = "", now: datetime) -> None:
        from ship_sent import append_record

        row = {"処理": kind, "注文番号": order, "客先注文番号": customer_no, "送り状番号": tracking,
               "状態": state, "理由": reason, "日時": now.strftime(TIME_FORMAT)}
        self.rows.append(row)
        if not self.dry_run:
            append_record(self.path, row, RECORD_COLUMNS)


# ---- 基幹 ----

class Kikan:
    """店舗の得意先CD で基幹を読む（PandoraDB 経由。読むだけ）。"""

    def __init__(self, cursor, customer_cd: str, today: date):
        self.cursor = cursor
        self.customer_cd = customer_cd
        self.today = today
        self._states = {}

    def direct(self, customer_no: str):
        """メーカー直送だけの注文か、納期は決まったか（No.67）。同じ回では 1 度だけ読む。"""
        if customer_no not in self._states:
            from rakuten_source import read_lines

            self._states[customer_no] = direct_state(read_lines(self.cursor, customer_no, self.customer_cd))
        return self._states[customer_no]

    def order_dates(self, customer_no: str) -> list[date]:
        from rakuten_source import read_order_dates

        return read_order_dates(self.cursor, customer_no, self.customer_cd)

    def info(self, customer_no: str) -> dict | None:
        from rakuten_source import read_info

        return read_info(self.cursor, customer_no, self.customer_cd)

    def slips(self, customer_no: str, lookback: timedelta = LOOKBACK) -> list[Slip]:
        from rakuten_source import read_slips

        return read_slips(self.cursor, customer_no, self.customer_cd, self.today - lookback, self.today)

    def multi(self, customer_no: str) -> bool:
        from rakuten_source import is_multi_warehouse

        return is_multi_warehouse(self.cursor, customer_no, self.customer_cd)


# ---- 計画 ----

@dataclass
class Plan:
    step: str
    order: object  # rakuten_rms.Order / yahoo_orders.YahooOrder
    number: str
    customer_no: str
    memo: str | None = None
    ship_date: str | None = None
    slips: list = field(default_factory=list)
    substatus: int | None = None
    store_status: int | None = None
    ship_status: bool = False
    carrier: str = ""
    skip: str = ""
    note_key: str = ""  # Yahoo の社内メモの記録用
    move: str = ""  # ⑤ の移動先（記録用）

    @property
    def sends(self) -> bool:
        return not self.skip and bool(self.memo or self.ship_date or self.slips or self.substatus
                                      or self.store_status or self.ship_status)


class StoreStopped(Exception):
    pass


def _todo_reason(slips: list[Slip], multi: bool, memo: str | None = "") -> str:
    reasons = []
    if memo_holds(memo):
        reasons.append("ひとことメモに Msg／※")
    if len(slips) > 1:
        reasons.append("送り状 2 件以上")
    if any(str(s.carrier).strip() == CARRIER_OTHER for s in slips):
        reasons.append("配送会社がその他")
    if any(int(s.flag or 0) == FLAG_NEKOPOS for s in slips):
        reasons.append("運送便フラグ")
    if multi:
        reasons.append("複数の倉庫")
    return "・".join(reasons) or "【未】のまま"


def _check_dates(kikan, records, result, plan_step, number, customer_no, order_date, today, now) -> str | None:
    """基幹の受注日を見る。受注が無ければ "none"、古い受注が混ざれば "old"（一度だけ知らせる）、よければ None。"""
    dates = kikan.order_dates(customer_no)
    if not dates:
        return "none"
    if order_date and not order_dates_ok(dates, order_date, today):
        reason = "古い受注が混ざる"
        if not records.noticed(number, reason):
            result.changed.append({"注文番号": number, "客先注文番号": customer_no, "理由": reason,
                                   "詳細": "基幹の受注日: " + ", ".join(sorted({d.isoformat() for d in dates}))})
            records.add(K_NOTICE, number, customer_no, tracking=reason, state=STATE_NOTICED, now=now)
        return "old"
    return None


def plan_rakuten(store, orders_by_step: dict, kikan, records: Records, result: StoreResult, *, today: date,
                 now: datetime) -> list[Plan]:
    sub_id = {SUB_DONE: store.substatus_ship_done, SUB_TODO: store.substatus_ship_todo}
    plans: list[Plan] = []
    for step in STEPS:
        for order in orders_by_step.get(step, []):
            number = order.number
            try:
                cno = customer_order_no(store, number)
            except ValueError as exc:
                plans.append(Plan(step, order, number, "", skip=str(exc)))
                continue
            plan = Plan(step, order, number, cno)
            plans.append(plan)
            check = _check_dates(kikan, records, result, step, number, cno, order.order_date, today, now)
            if check == "old":
                plan.skip = "古い受注が混ざる"
                continue

            if step == "info":
                # ② はステータスごとに 1 回（100 のときと、300 で「■」が付いたとき。今の運用と同じ）
                stage = str(order.progress)
                if records.has(K_INFO, number, stage):
                    plan.skip = "送った記録あり"
                    continue
                info = kikan.info(cno) if check is None else None
                if info is None:
                    plan.skip = "基幹に受注が無い"
                    continue
                memo = build_memo(info["memo"], order.memo)
                if len(memo) > RMS_MEMO_MAX:
                    # RMS は 1,000 文字を超えるメモを断る。② を丸ごと送らずに一度だけ知らせる（No.51 Task 6）
                    plan.skip = reason = "ひとことメモが 1,000 文字を超える"
                    if not records.noticed(number, reason):
                        result.changed.append({"注文番号": number, "客先注文番号": cno, "理由": reason,
                                               "詳細": f"基幹のメモと今のメモを合わせて {len(memo)} 文字。管理画面でメモを短くしてください"})
                        records.add(K_NOTICE, number, cno, tracking=reason, state=STATE_NOTICED, now=now)
                    continue
                if not records.has(K_MEMO, number, stage) and memo != order.memo and not _starts_with(order.memo, info["memo"]):
                    plan.memo = memo
                if not records.has(K_SHIPDATE, number, stage) and _can_date(order, records):
                    plan.ship_date = info_shipping_date(order.shipping_date, info["ship"])
                # サンクス【未】にするのは 300 の「■」の注文だけ。100 はメモ（と発送日）だけ（2026-12-15 丸岡さん）
                if order.progress == PROGRESS_WAIT_SHIP:
                    plan.substatus = store.substatus_thanks
                if not plan.sends:
                    plan.skip = "メモは送り済み"
                continue

            if step in ("thanks", "direct"):
                # 「サンクス【未】」「発送待ち」は、直送だけなら ⑤、それ以外は ④ で扱う
                state = kikan.direct(cno) if check is None else None
                is_direct = state is not None and state.kind != DIRECT_OTHER
                other = "direct" if step == "thanks" else "thanks"
                if is_direct != (step == "direct"):
                    if other in orders_by_step and order.substatus_id in (store.substatus_thanks, store.substatus_wait):
                        plans.pop()  # もう一方の処理で扱う
                    else:
                        plan.skip = "メーカー直送だけの注文（⑤ で扱う）" if is_direct else "メーカー直送だけではない"
                    continue
                if step == "direct":
                    _plan_direct(plan, store, order, state, kikan, records, result, today)
                    continue
                if _is_old(order.order_date, today):
                    plan.skip = "受注から 30 日を過ぎた（直送ではない）"
                    continue
                if order.substatus_id == store.substatus_wait:
                    # 在庫品の「発送待ち」は動かさない。空の発送日だけを入れる（No.70）
                    plan.ship_date = _late_date(order, kikan, cno, records, today) if check is None else None
                    if plan.ship_date is None:
                        plan.skip = "発送日は入れない（発送待ちのまま）"
                    continue

            slips = kikan.slips(cno) if check is None else []
            if step == "thanks":
                multi = kikan.multi(cno) if slips else False
                shipped_today = any(s.ship_date == today for s in slips)
                shipping_today = False
                if not shipped_today and check is None:
                    info = kikan.info(cno)
                    shipping_today = bool(info) and today in ship_dates(info["ship"])
                d = decide_thanks(slips, today, multi_warehouse=multi, sent=records.slips(number),
                                  shipping_today=shipping_today)
                # ひとことメモに Msg／※ があれば【済】にしない（① ④ とも。2026-12-15 丸岡さん）
                if d.substatus == SUB_DONE and memo_holds(order.memo):
                    d.substatus = SUB_TODO
                if d.substatus is None:
                    plan.ship_date = _late_date(order, kikan, cno, records, today) if check is None else None
                    if plan.ship_date is None:
                        plan.skip = "出荷日が今日ではない（サンクス【未】のまま）"
                    continue
                plan.slips = d.send
                if not d.send and not records.slips(number) and check is None:  # 送り状には発送日も付くので、送る回・送った後は入れない
                    plan.ship_date = _late_date(order, kikan, cno, records, today, moving=True)
                plan.substatus = sub_id[d.substatus]
                if d.substatus == SUB_TODO and shipped_today:
                    result.todo.append({"注文番号": number, "客先注文番号": cno,
                                        "理由": _todo_reason(slips, multi, order.memo)})
                continue

            # ship
            foreign = foreign_numbers(_rms_numbers(order), slips)
            state = None
            if check is None and (_is_old(order.order_date, today) or not slips or foreign or any(not s.ship_date for s in slips)):
                state = kikan.direct(cno)
            is_direct = state is not None and state.kind != DIRECT_OTHER
            if _is_old(order.order_date, today) and not is_direct:
                plan.skip = "受注から 30 日を過ぎた（直送ではない）"
                continue
            if is_direct:
                slips = fill_ship_date(slips or kikan.slips(cno, DIRECT_LOOKBACK), state.ship_date)
                foreign = foreign_numbers(_rms_numbers(order), slips)
                # 人が直接入れた番号に、重ねて足さない（自動で送った番号が後で変わったものは、下の「変わった」で知らせる）
                if [n for n in foreign if n not in records.slips(number)]:
                    plan.skip = FOREIGN_REASON
                    result.todo.append({"注文番号": number, "客先注文番号": cno, "理由": FOREIGN_REASON})
                    continue
            if not slips:
                plan.skip = "送り状なし"
                continue
            multi = kikan.multi(cno)
            d = decide_ship(slips, multi_warehouse=multi, sent=records.slips(number))
            # ひとことメモに Msg／※ があれば【済】にしない（① ④ とも。2026-12-15 丸岡さん）
            if d.substatus == SUB_DONE and memo_holds(order.memo):
                d.substatus = SUB_TODO if d.send else None
            if d.changed:
                plan.skip = "送った後に送り状が変わった"
                if not records.noticed(number, plan.skip):
                    result.changed.append({"注文番号": number, "客先注文番号": cno, "理由": plan.skip,
                                           "詳細": "送った: " + ", ".join(sorted(records.slips(number)))
                                                   + " / 今: " + ", ".join(s.key for s in slips)})
                    records.add(K_NOTICE, number, cno, tracking=plan.skip, state=STATE_NOTICED, now=now)
                continue
            plan.slips = d.send
            # 検索の条件がすでに【未】なので、【未】へは変えない
            plan.substatus = sub_id[SUB_DONE] if d.substatus == SUB_DONE else None
            if d.substatus != SUB_DONE:
                result.todo.append({"注文番号": number, "客先注文番号": cno,
                                    "理由": _todo_reason(slips, multi, order.memo)})
            if not plan.sends:
                plan.skip = "送り済み"
    return plans


def _rms_numbers(order) -> list[str]:
    return [s.number for p in order.packages for s in p.shippings if s.number]


def _is_old(order_date: date | None, today: date) -> bool:
    """受注から 30 日を過ぎた注文。直送のために 60 日まで探すが、直送でなければ今までどおり扱わない。"""
    return bool(order_date) and order_date < today - LOOKBACK


def _can_date(order, records: Records) -> bool:
    """発送日だけを入れられるか。発送明細が無ければ足すので、送付先が要る。
    足すのは 1 回だけ（RMS の反映が遅れたときに、次の回で重ねて足さない）。"""
    if not order.packages or not order.packages[0].basket_id:
        return False
    return bool(order.packages[0].shippings) or not records.has(K_SHIPDATE, order.number)


def _late_date(order, kikan, customer_no: str, records: Records, today: date, *, moving: bool = False) -> str | None:
    """④ 在庫品に後から入れる発送日（No.70）。1 つの注文に 1 回だけ（人が消したものを入れ直さない）。"""
    if order.shipping_date.strip() or records.has(K_SHIPDATE, order.number) or not _can_date(order, records):
        return None
    info = kikan.info(customer_no)
    return late_shipping_date(order.shipping_date, info["ship"], today, moving=moving) if info else None


def _plan_direct(plan: Plan, store, order, state, kikan, records: Records, result: StoreResult, today: date) -> None:
    """⑤ メーカー直送の振り分け（仕様「楽天の規則」の表）。"""
    place = {store.substatus_thanks: PLACE_THANKS, store.substatus_maker: PLACE_MAKER,
             store.substatus_wait: PLACE_WAIT}.get(order.substatus_id)
    move = direct_move(place, state, today)
    if move is None:
        plan.skip = "動かさない（納期が未回答・出荷日が先・出荷日なし）"
        return
    can_date = _can_date(order, records)
    ship_date = state.ship_date.isoformat() if state.ship_date else None

    if move == MOVE_DATE:
        if can_date and not order.shipping_date.strip():
            plan.ship_date = ship_date
        else:
            plan.skip = "出荷日は入っている（サンクス【未】のまま）"
        return

    if move in (MOVE_MAKER, MOVE_THANKS):
        plan.move = PLACE_MAKER if move == MOVE_MAKER else PLACE_THANKS
        if records.has(K_MOVE, plan.number, plan.move):
            plan.skip = "一度移した注文（人が戻したものは動かさない）"
            return
        if move == MOVE_MAKER:
            plan.substatus = store.substatus_maker
            return
        plan.substatus = store.substatus_thanks
        if can_date and order.shipping_date.strip()[:10] != ship_date:
            plan.ship_date = ship_date
        memo = remove_waiting(order.memo)
        if memo != order.memo:
            plan.memo = memo
        return

    # MOVE_SHIP: 出荷日になった。④ と同じ規則で【済】か【未】へ
    slips = fill_ship_date(kikan.slips(plan.customer_no, DIRECT_LOOKBACK), state.ship_date)
    foreign = foreign_numbers(_rms_numbers(order), slips)
    sent = records.slips(plan.number)
    send = [] if foreign else [s for s in slips if s.key not in sent]
    done = bool(slips) and not foreign and ship_done(slips, multi_warehouse=False) and not memo_holds(order.memo)
    plan.move = SUB_DONE if done else SUB_TODO
    if records.has(K_MOVE, plan.number, plan.move) and not send:
        plan.skip = "一度移した注文（人が戻したものは動かさない）"
        return
    plan.slips = send
    plan.substatus = store.substatus_ship_done if done else store.substatus_ship_todo
    if not done and (slips or foreign):
        result.todo.append({"注文番号": plan.number, "客先注文番号": plan.customer_no,
                            "理由": FOREIGN_REASON if foreign else _todo_reason(slips, False, order.memo)})


def _starts_with(current: str | None, kikan_memo: str | None) -> bool:
    head = str(kikan_memo or "").strip()
    return bool(head) and str(current or "").startswith(head)


def _read_notes(api, number: str) -> str | None:
    """今の社内メモ。その注文だけのエラーなら「読めない」とし、ほかの更新は続ける。"""
    from yahoo_orders import YahooOrderError

    try:
        return api.get_notes(number)
    except YahooOrderError as exc:
        print(f"社内メモを読めませんでした {number} {exc}")
        return None


def _plan_notes(plan: Plan, kikan, api, records: Records, result: StoreResult, now: datetime) -> None:
    """Yahoo の社内メモの前に、基幹のメモを 1 回だけ足す。読めないときは書かない（消さないため）。"""
    from yahoo_orders import NOTES_MAX_BYTES

    number, reason = plan.number, f"社内メモが {NOTES_MAX_BYTES:,} バイトを超える"
    plan.note_key = "add"
    if records.has(K_NOTES, number, plan.note_key):
        plan.skip = "送った記録あり"
        return
    if records.noticed(number, reason):
        plan.skip = reason
        return
    info = kikan.info(plan.customer_no)
    head = clean_memo(info["memo"]).strip() if info else ""
    if not head:
        plan.skip = "基幹のメモが無い"
        return
    current = _read_notes(api, number)
    if current is None:
        plan.skip = "今の社内メモを読めない（書かない）"
        return
    if current.startswith(head):
        plan.skip = "同じメモが先頭にある"
        return
    memo = build_memo(head, current).rstrip()
    if notes_too_long(memo):
        plan.skip = reason
        result.changed.append({"注文番号": number, "客先注文番号": plan.customer_no, "理由": reason,
                               "詳細": "基幹のメモと今のメモを合わせると長すぎます。管理画面でメモを短くしてください"})
        records.add(K_NOTICE, number, plan.customer_no, tracking=reason, state=STATE_NOTICED, now=now)
        return
    plan.memo = memo


def _plan_yahoo_direct(plan: Plan, order, state, kikan, records: Records, result: StoreResult, today: date) -> None:
    """Yahoo のメーカー直送の注文（仕様「Yahoo の規則」の表）。"""
    number, status = plan.number, order.store_status
    if state.kind == DIRECT_WAITING:
        if status != YAHOO_STATUS_START:
            plan.skip = "動かさない（納期が未回答）"
        elif records.has(K_MOVE, number, PLACE_MAKER):
            plan.skip = "一度移した注文（人が戻したものは動かさない）"
        else:
            plan.store_status, plan.move = YAHOO_STATUS_MAKER, PLACE_MAKER
        return
    if state.ship_date is None:
        plan.skip = "動かさない（出荷日なし）"
        return
    if status != YAHOO_STATUS_SHIP_WAIT:
        if records.has(K_MOVE, number, PLACE_WAIT):
            plan.skip = "一度移した注文（人が戻したものは動かさない）"
            return
        plan.store_status, plan.move = YAHOO_STATUS_SHIP_WAIT, PLACE_WAIT
        plan.ship_date = state.ship_date.strftime("%Y%m%d")
    if state.ship_date > today:
        if not plan.sends:
            plan.skip = "動かさない（出荷日が先）"
        return
    # 出荷日になった。出荷済みの注文を戻さないよう、「出荷可」の注文だけを出荷処理中にする
    plan.ship_status = order.ship_status == YAHOO_SHIP_STATUS_READY
    slips = fill_ship_date(kikan.slips(plan.customer_no, DIRECT_LOOKBACK), state.ship_date)
    if order.invoices:  # 入っている番号は上書きしない
        if [n for n in foreign_numbers(order.invoices, slips) if n not in records.slips(number)]:
            result.todo.append({"注文番号": number, "客先注文番号": plan.customer_no, "理由": FOREIGN_REASON})
    else:
        _put_yahoo_slips(plan, slips, records, result)
    if not plan.sends:
        plan.skip = plan.skip or "送るものなし"


def _put_yahoo_slips(plan: Plan, slips: list[Slip], records: Records, result: StoreResult) -> None:
    """伝票番号が空の注文に入れる番号を決める（ストアステータスは変えない）。"""
    send, rest = yahoo_invoices(slips)
    if rest:
        result.todo.append({"注文番号": plan.number, "客先注文番号": plan.customer_no,
                            "理由": YAHOO_REST_REASON + ", ".join(s.key for s in rest)})
    sent = records.slips(plan.number)
    if not send or any(s.key in sent for s in send):  # 一度送った番号は、人が消しても入れ直さない
        return
    plan.slips = send
    plan.carrier = yahoo_carrier(send[0].carrier)
    if send[0].ship_date:
        plan.ship_date = send[0].ship_date.strftime("%Y%m%d")


def plan_yahoo(store, orders: list, kikan, records: Records, result: StoreResult, steps, *, today: date,
               now: datetime, api=None) -> list[Plan]:
    plans: list[Plan] = []
    for order in orders:
        number = order.order_id
        try:
            cno = customer_order_no(store, number)
        except ValueError as exc:
            plans.append(Plan("info", order, number, "", skip=str(exc)))
            continue
        order_date = order.order_time.date() if order.order_time else None
        status = order.store_status
        if (status == YAHOO_STATUS_SHIP_WAIT and order.invoices and order.ship_status != YAHOO_SHIP_STATUS_READY
                and set(order.invoices) <= records.slips(number)):
            continue  # 自動で番号まで入れ終えた注文
        check = _check_dates(kikan, records, result, "info", number, cno, order_date, today, now)
        if check is not None:
            plans.append(Plan("info", order, number, cno,
                              skip="古い受注が混ざる" if check == "old" else "基幹に受注が無い"))
            continue
        state = kikan.direct(cno)
        is_direct = state.kind != DIRECT_OTHER
        if not is_direct and _is_old(order_date, today):
            plans.append(Plan("info", order, number, cno, skip="受注から 30 日を過ぎた（直送ではない）"))
            continue
        if status == YAHOO_STATUS_START and STEP_NOTES in steps:
            plan = Plan(STEP_NOTES, order, number, cno)
            plans.append(plan)
            _plan_notes(plan, kikan, api, records, result, now)
        if is_direct or status == YAHOO_STATUS_MAKER:
            if "direct" in steps:
                plan = Plan("direct", order, number, cno)
                if is_direct:
                    _plan_yahoo_direct(plan, order, state, kikan, records, result, today)
                else:
                    plan.skip = "メーカー直送だけではない"
                if status == YAHOO_STATUS_MAKER and plan.move == PLACE_WAIT and not plan.skip:
                    # 納期が決まったので、社内メモの「納期未回答」を消す。読めなければ、消さずに移す
                    current = _read_notes(api, number)
                    memo = remove_waiting(current)
                    if current and memo != current and not notes_too_long(memo):
                        plans.append(Plan(STEP_NOTES, order, number, cno, memo=memo, note_key="strip"))
                plans.append(plan)
            continue
        if status == YAHOO_STATUS_SHIP_WAIT:
            # 在庫品: 発送待ちへ移した後に販売管理へ入った番号を、空の注文にだけ入れる
            if "ship" in steps:
                plan = Plan("ship", order, number, cno)
                plans.append(plan)
                if not order.invoices:
                    _put_yahoo_slips(plan, kikan.slips(cno), records, result)
                if not plan.sends:
                    plan.skip = "番号は入っている" if order.invoices else "送り状なし・送り済み"
            continue
        if "info" in steps:
            plan = Plan("info", order, number, cno)
            plans.append(plan)
            info = kikan.info(cno)
            change = yahoo_info_change(first_ship_date(info["ship"]) if info else None, today)
            key = _yahoo_info_key(change)
            if change is None:
                plan.skip = "出荷日なし"
            elif records.has(K_YINFO, number, key):
                plan.skip = "送った記録あり"
            else:
                plan.ship_date = change.ship_date
                plan.store_status = change.store_status
                plan.ship_status = change.ship_status_change
        if "ship" in steps:
            plan = Plan("ship", order, number, cno)
            plans.append(plan)
            slips = kikan.slips(cno)
            if not slips:
                plan.skip = "送り状なし"
                continue
            send, rest = yahoo_invoices(slips)
            sent = records.slips(number)
            if sent and not sent <= {s.key for s in slips}:
                plan.skip = "送った後に送り状が変わった"
                if not records.noticed(number, plan.skip):
                    result.changed.append({"注文番号": number, "客先注文番号": cno, "理由": plan.skip,
                                           "詳細": "送った: " + ", ".join(sorted(sent)) + " / 今: "
                                                   + ", ".join(s.key for s in slips)})
                    records.add(K_NOTICE, number, cno, tracking=plan.skip, state=STATE_NOTICED, now=now)
                continue
            if rest:
                result.todo.append({"注文番号": number, "客先注文番号": cno,
                                    "理由": YAHOO_REST_REASON + ", ".join(s.key for s in rest)})
            if all(s.key in sent for s in send):
                plan.skip = "送り済み"
                continue
            plan.slips = send
            plan.carrier = yahoo_carrier(send[0].carrier)
            first = send[0].ship_date
            plan.ship_date = first.strftime("%Y%m%d") if first else None
            plan.store_status = 5 if first == today else None
    return plans


YAHOO_REST_REASON = "Yahoo に送れない送り状（3 件目以降・別の配送会社）: "


def _yahoo_info_key(change) -> str:
    if change is None:
        return ""
    return change.ship_date + ("/5" if change.store_status else "")


# ---- 監査 ----

def write_audit(path: Path, plans: list[Plan]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=AUDIT_COLUMNS)
        writer.writeheader()
        for p in plans:
            writer.writerow({
                "処理": p.step, "注文番号": p.number, "客先注文番号": p.customer_no,
                "扱い": "送る" if p.sends else "送らない",
                "メモ": p.memo or "", "発送日": p.ship_date or "",
                "送り状": " ".join(s.key for s in p.slips),
                "配送会社": p.carrier or " ".join(str(s.carrier) for s in p.slips),
                "サブステータス": p.substatus or (p.store_status or ""),
                "理由": p.skip,
            })
    print(f"audit {path}")


# ---- 実行 ----

def _error(result, records, plan, reason, now, errors: list[int]) -> None:
    kind = plan.step
    if not records.errored(kind, plan.number):
        result.errors.append({"処理": plan.step, "注文番号": plan.number, "客先注文番号": plan.customer_no, "理由": reason})
    records.add(kind, plan.number, plan.customer_no, state=STATE_ERROR, reason=reason, now=now)
    errors[0] += 1
    print(f"error {plan.step} {plan.number} {reason}")
    if too_many_errors(errors[0]):
        raise StoreStopped(f"エラーが {errors[0]} 件になったため止めました")


MOVE_LABELS = {
    PLACE_MAKER: "メーカー納期未へ",
    PLACE_THANKS: "サンクス【未】へ戻す",
    PLACE_WAIT: "発送待ちへ",  # Yahoo だけ
    SUB_DONE: "送り状番号反映【済】へ",
    SUB_TODO: "送り状番号反映【未】へ",
}


def execute_rakuten(plans: list[Plan], rms, records: Records, result: StoreResult, *, now: datetime,
                    write_tt200=None) -> None:
    from rakuten_rms import RmsOrderError, Shipping

    errors = [0]
    for plan in plans:
        if not plan.sends:
            continue
        number, cno = plan.number, plan.customer_no
        stage = plan.step if plan.step == "direct" else str(plan.order.progress)
        done = []
        try:
            if plan.memo is not None:
                rms.update_memo(number, plan.memo)
                records.add(K_MEMO, number, cno, tracking=stage, now=now)
                done.append("メモ")
            if plan.ship_date:
                package = plan.order.packages[0]
                # 発送明細が無ければ、送り状番号なしで 1 件足す（No.70）
                s = package.shippings[0] if package.shippings else Shipping(None, "", "", "")
                rms.update_shipping(number, package.basket_id,
                                    [Shipping(s.detail_id, s.number, s.company, plan.ship_date)])
                records.add(K_SHIPDATE, number, cno, tracking=stage, now=now)
                done.append(f"発送日 {plan.ship_date}")
            if plan.slips:
                _send_rakuten_slips(rms, plan, Shipping)
                for slip in plan.slips:
                    records.add(K_SLIP, number, cno, tracking=slip.key, now=now)
                done.append("送り状 " + " ".join(s.key for s in plan.slips))
            if plan.substatus:
                rms.update_substatus(number, plan.substatus)
                if plan.move:
                    records.add(K_MOVE, number, cno, tracking=plan.move, now=now)
                done.append(MOVE_LABELS.get(plan.move) or f"サブステータス {plan.substatus}")
            if plan.step == "info":
                records.add(K_INFO, number, cno, tracking=stage, now=now)
                if write_tt200 is not None:
                    write_tt200(number)
        except RmsOrderError as exc:
            _error(result, records, plan, str(exc), now, errors)
            continue
        result.updated.append({"処理": plan.step, "注文番号": number, "客先注文番号": cno, "内容": "、".join(done)})
        print(f"updated {plan.step} {number} {'、'.join(done)}")


def _send_rakuten_slips(rms, plan: Plan, Shipping) -> None:
    """送り状を発送明細へ入れる。RMS ですでに入っている番号は送らない。空の明細から使い、足りなければ足す。"""
    package = plan.order.packages[0] if plan.order.packages else None
    if package is None:
        raise _order_error("送付先（basketId）が無い注文です")
    existing = {"".join(s.number.split()) for s in package.shippings if s.number}
    blanks = [s for s in package.shippings if not s.number]
    models = []
    for slip in plan.slips:
        if slip.key in existing:
            continue
        ship_date = slip.ship_date.isoformat() if slip.ship_date else ""
        target = blanks.pop(0) if blanks else None
        models.append(Shipping(target.detail_id if target else None, slip.key, slip.carrier or CARRIER_OTHER, ship_date))
    if models:
        rms.update_shipping(plan.number, package.basket_id, models)


def _order_error(message: str):
    from rakuten_rms import RmsOrderError

    return RmsOrderError(message)


def execute_yahoo(plans: list[Plan], api, records: Records, result: StoreResult, *, now: datetime) -> None:
    from yahoo_orders import YahooOrderError

    errors, note_errors = [0], 0
    for plan in plans:
        if not plan.sends:
            continue
        if plan.step == STEP_NOTES and too_many_errors(note_errors):
            continue  # 社内メモだけが失敗し続けるとき、ほかの更新は止めない
        number, cno = plan.number, plan.customer_no
        ship_date = datetime.strptime(plan.ship_date, "%Y%m%d").date() if plan.ship_date else None
        try:
            if plan.step == STEP_NOTES:
                api.change_order(number, notes=plan.memo)
                records.add(K_NOTES, number, cno, tracking=plan.note_key, now=now)
                content = "社内メモ" if plan.note_key == "add" else "社内メモの「納期未回答」を消す"
            elif plan.step == "direct":
                content = _send_yahoo_direct(plan, api, records, ship_date, now)
            elif plan.step == "info":
                api.change_order(number, ship_date=ship_date, store_status=plan.store_status)
                if plan.ship_status:
                    api.ship_status_processing(number)
                records.add(K_YINFO, number, cno, tracking=_yahoo_info_key_of(plan), now=now)
                content = f"出荷日 {plan.ship_date}" + ("・発送待ち・出荷処理中" if plan.ship_status else "")
            else:
                api.change_order(number, ship_date=ship_date, store_status=plan.store_status,
                                 ship_company=plan.carrier, invoices=tuple(s.key for s in plan.slips))
                for slip in plan.slips:
                    records.add(K_SLIP, number, cno, tracking=slip.key, now=now)
                content = f"送り状 {' '.join(s.key for s in plan.slips)}（{plan.carrier}）"
        except YahooOrderError as exc:
            if plan.step == STEP_NOTES:
                note_errors += 1
                _error(result, records, plan, str(exc), now, [0])
            else:
                _error(result, records, plan, str(exc), now, errors)
            continue
        result.updated.append({"処理": plan.step, "注文番号": number, "客先注文番号": cno, "内容": content})
        print(f"updated {plan.step} {number} {content}")


def _send_yahoo_direct(plan: Plan, api, records: Records, ship_date: date | None, now: datetime) -> str:
    number, cno, done = plan.number, plan.customer_no, []
    if plan.store_status or plan.slips:
        api.change_order(number, ship_date=ship_date, store_status=plan.store_status, ship_company=plan.carrier,
                         invoices=tuple(s.key for s in plan.slips))
        if plan.move:
            records.add(K_MOVE, number, cno, tracking=plan.move, now=now)
            done.append(MOVE_LABELS[plan.move])
        if ship_date:
            done.append(f"出荷日 {plan.ship_date}")
        for slip in plan.slips:
            records.add(K_SLIP, number, cno, tracking=slip.key, now=now)
        if plan.slips:
            done.append(f"送り状 {' '.join(s.key for s in plan.slips)}（{plan.carrier}）")
    if plan.ship_status:
        api.ship_status_processing(number)
        done.append("出荷処理中")
    return "、".join(done)


def _yahoo_info_key_of(plan: Plan) -> str:
    return (plan.ship_date or "") + ("/5" if plan.store_status else "")


# ---- 店舗ごとの 1 回分 ----

def run_rakuten(store, rms, kikan, records: Records, *, now: datetime, steps, order: str | None, dry_run: bool,
                audit_path: Path, write_tt200=None, memos=None) -> StoreResult:
    from rakuten_rms import NO_SUBSTATUS, RmsStop

    result = StoreResult(store.name, store.label)
    today = now.date()
    try:
        result.expiry = rms.license_expiry()
        if result.expiry <= now:
            raise StoreStopped(f"licenseKey の期限が切れています（{result.expiry:%Y-%m-%d %H:%M}）")
        if memos is not None and STEP_MEMO in steps:
            send_memos(store, rms, memos, result, now=now, order=order, dry_run=dry_run,
                       audit_path=audit_path.with_name(audit_path.name.replace("audit_", "audit_memo_")))
        searches = {
            "info": [([PROGRESS_WAIT_CONFIRM], [NO_SUBSTATUS]), ([PROGRESS_WAIT_SHIP], [NO_SUBSTATUS])],
            "thanks": [([PROGRESS_WAIT_SHIP], [sub]) for sub in (store.substatus_thanks, store.substatus_wait)],
            "direct": [([PROGRESS_WAIT_SHIP], [sub]) for sub in
                       (store.substatus_thanks, store.substatus_maker, store.substatus_wait)],
            "ship": [([PROGRESS_WAIT_SHIP], [store.substatus_ship_todo])],
        }
        found: dict[tuple, list[str]] = {}  # 同じ検索は 1 回だけ（サンクス【未】・発送待ちは ④ と ⑤ で使う）
        numbers_by_step = {}
        for step in STEPS:
            if step not in steps:
                continue
            numbers = []
            for progresses, subs in searches[step]:
                key = (*progresses, *subs)
                if key not in found:
                    found[key] = rms.search_orders(progresses, subs, now - (LOOKBACK if step == "info" else DIRECT_LOOKBACK), now)
                numbers += found[key]
            if order:
                numbers = [n for n in numbers if n == order]
            numbers_by_step[step] = list(dict.fromkeys(numbers))
        all_numbers = list(dict.fromkeys(n for ns in numbers_by_step.values() for n in ns))
        orders = {o.number: o for o in rms.get_orders(all_numbers)} if all_numbers else {}
        orders_by_step = {step: [orders[n] for n in ns if n in orders] for step, ns in numbers_by_step.items()}
        if "info" in orders_by_step:
            orders_by_step["info"] = [o for o in orders_by_step["info"]
                                      if is_info_target(o.progress, o.substatus_id, o.memo)]
        print(f"{store.name} 対象 " + " ".join(f"{s}={len(v)}" for s, v in orders_by_step.items()))
        plans = plan_rakuten(store, orders_by_step, kikan, records, result, today=today, now=now)
        if plans:
            write_audit(audit_path, plans)
        _print_plans(plans)
        if not dry_run:
            execute_rakuten(plans, rms, records, result, now=now, write_tt200=write_tt200)
        else:
            _dry_updates(result, plans)
    except (RmsStop, StoreStopped) as exc:
        result.stopped = str(exc)
        print(f"stop {store.name} {exc}")
    return result


def send_memos(store, rms, memos, result: StoreResult, *, now: datetime, order: str | None, dry_run: bool,
               audit_path: Path) -> None:
    """注残警告のメモを、今のひとことメモの後ろに書き足す（No.51。docs/注残警告_RMSメモ_仕様.md）。

    RMS に注文が無い・1,000 文字を超える・RMS に断られた（不正文字など）は送らない（skipped）にして知らせる。
    通信・5xx・認証のエラー（RmsStop）は error にして次の回にやり直し、MAX_TRIES 回目で送らないにして知らせる。"""
    from rakuten_rms import RmsOrderError, RmsStop
    from rms_memo_queue import ERROR, MAX_TRIES, SENT, SKIPPED

    jobs = memos.for_prefix(store.order_prefix)
    if order:
        jobs = [j for j in jobs if j.order_ref == order]
    if not jobs:
        return
    print(f"{store.name} 対象 memo={len(jobs)}")
    audit: list[Plan] = []

    def skip(job, reason: str, customer_no: str) -> None:
        memos.mark(job, SKIPPED, now, reason)
        result.errors.append({"処理": STEP_MEMO, "注文番号": job.order_ref, "客先注文番号": customer_no,
                              "理由": "注残警告のメモを送りません: " + reason})
        audit.append(Plan(STEP_MEMO, None, job.order_ref, customer_no, memo=job.memo, skip=reason))
        print(f"  送らない memo {job.order_ref} {reason}")

    job = None
    try:
        orders = {o.number: o for o in rms.get_orders(list(dict.fromkeys(j.order_ref for j in jobs)))}
        texts = {n: o.memo for n, o in orders.items()}  # 同じ注文の 2 件目は、足した後のメモに足す
        for job in jobs:
            customer_no = customer_order_no(store, job.order_ref)
            current = orders.get(job.order_ref)
            if current is None:
                skip(job, "RMS に注文がありません", customer_no)
                continue
            memo = append_memo(texts[job.order_ref], job.memo)
            if memo is None:
                skip(job, "ひとことメモが 1,000 文字を超える", customer_no)
                continue
            if memo == (texts[job.order_ref] or "").rstrip():
                memos.mark(job, SENT, now, "もう書いてあった", tried=False)  # 前の回の途中で止まった分
                print(f"  送らない memo {job.order_ref} もう書いてあった")
                continue
            audit.append(Plan(STEP_MEMO, current, job.order_ref, customer_no, memo=memo))
            print(f"  送る memo {job.order_ref}")
            if not dry_run:
                try:
                    rms.update_memo(job.order_ref, memo)
                except RmsOrderError as exc:
                    audit.pop()
                    skip(job, f"RMS に断られました: {exc}", customer_no)
                    continue
                memos.mark(job, SENT, now)
            texts[job.order_ref] = memo
            result.updated.append({"処理": STEP_MEMO, "注文番号": job.order_ref, "客先注文番号": customer_no,
                                   "内容": "メモを書き足す: " + job.memo})
        job = None
    except RmsStop as exc:
        if job is not None and not dry_run:
            if job.tries + 1 >= MAX_TRIES:
                skip(job, f"{MAX_TRIES} 回送れませんでした: {exc}", customer_order_no(store, job.order_ref))
            else:
                memos.mark(job, ERROR, now, str(exc))
        raise
    finally:
        if audit:
            write_audit(audit_path, audit)


def run_memo_only(store, rms, memos, *, now: datetime, order: str | None, dry_run: bool, audit_path: Path) -> StoreResult:
    """--only memo の 1 店舗分。licenseKey の期限や注文の検索はしない（5 分ごとなので軽く）。"""
    from rakuten_rms import RmsStop

    result = StoreResult(store.name, store.label)
    try:
        send_memos(store, rms, memos, result, now=now, order=order, dry_run=dry_run, audit_path=audit_path)
    except RmsStop as exc:
        result.stopped = str(exc)
        print(f"stop {store.name} {exc}")
    return result


def run_yahoo(store, api, kikan, records: Records, *, now: datetime, steps, order: str | None, dry_run: bool,
              audit_path: Path) -> StoreResult:
    from yahoo_orders import YahooStop

    result = StoreResult(store.name, store.label)
    today = now.date()
    try:
        orders, seen = [], set()
        statuses = [YAHOO_STATUS_START]
        if "direct" in steps:
            statuses.append(YAHOO_STATUS_MAKER)
        if "direct" in steps or "ship" in steps:
            statuses.append(YAHOO_STATUS_SHIP_WAIT)
        for status in statuses:
            for o in api.list_orders(status, now - DIRECT_LOOKBACK, now):
                if o.order_id not in seen:
                    seen.add(o.order_id)
                    orders.append(o)
        if order:
            orders = [o for o in orders if o.order_id == order]
        print(f"{store.name} 対象 {len(orders)}")
        plans = plan_yahoo(store, orders, kikan, records, result, steps, today=today, now=now, api=api)
        if plans:
            write_audit(audit_path, plans)
        _print_plans(plans)
        if not dry_run:
            execute_yahoo(plans, api, records, result, now=now)
        else:
            _dry_updates(result, plans)
    except (YahooStop, StoreStopped) as exc:
        result.stopped = str(exc)
        print(f"stop {store.name} {exc}")
    return result


def _print_plans(plans: list[Plan]) -> None:
    for p in plans:
        if p.sends or p.store_status:
            print(f"  送る {p.step} {p.number} メモ={'あり' if p.memo else '-'} 発送日={p.ship_date or '-'} "
                  f"送り状={' '.join(s.key for s in p.slips) or '-'} サブステータス={p.substatus or '-'}")
        else:
            print(f"  送らない {p.step} {p.number} {p.skip}")


def _dry_updates(result: StoreResult, plans: list[Plan]) -> None:
    for p in plans:
        if p.sends or p.store_status:
            content = "、".join(x for x in (
                "メモ" if p.memo else "", f"発送日 {p.ship_date}" if p.ship_date else "",
                "送り状 " + " ".join(s.key for s in p.slips) if p.slips else "",
                (MOVE_LABELS.get(p.move) or f"サブステータス {p.substatus}") if p.substatus else "",
                (MOVE_LABELS.get(p.move) or f"ストアステータス {p.store_status}") if p.store_status else "",
                "出荷処理中" if p.ship_status else "") if x)
            result.updated.append({"処理": p.step, "注文番号": p.number, "客先注文番号": p.customer_no, "内容": content})


# ---- 起動 ----

def parse_args(args: list[str]) -> dict:
    opts = {"stores": list(ALL_STORES), "steps": [STEP_MEMO, *STEPS, STEP_NOTES], "dry_run": False, "order": None}
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--dry-run":
            opts["dry_run"] = True
        elif a in ("--store", "--only", "--order"):
            if i + 1 >= len(args):
                raise SystemExit(f"{a} の値がありません")
            value = args[i + 1].strip()
            i += 1
            if a == "--store":
                opts["stores"] = list(ALL_STORES) if value == "all" else [get_store(value).name]
            elif a == "--only":
                if value not in (*STEPS, STEP_MEMO, STEP_NOTES):
                    raise SystemExit(f"--only は {' / '.join((*STEPS, STEP_MEMO, STEP_NOTES))} のどれか: {value}")
                opts["steps"] = [value]
            else:
                opts["order"] = value
        else:
            raise SystemExit(f"知らない引数: {a}")
        i += 1
    return opts


class Lock:
    """同じ時刻に 2 つ動かないためのファイル。古すぎるもの（前の回が落ちた）は消して進む。"""

    def __init__(self, path: Path):
        self.path = path
        self.held = False

    def acquire(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and now - self.path.stat().st_mtime > LOCK_STALE.total_seconds():
            self.path.unlink(missing_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        self.held = True
        return True

    def release(self) -> None:
        if self.held:
            self.path.unlink(missing_ok=True)
            self.held = False


def _main_yahoo_auth(args: list[str]) -> int:
    from yahoo_orders import YahooStop, reauthorize

    try:
        if args != ["--yahoo-auth"]:
            raise YahooStop("--yahoo-auth はほかの引数と一緒に使えません")
        reauthorize()
    except (YahooStop, SystemExit) as exc:
        print(f"認可し直せませんでした。{exc}")
        return 1
    except (EOFError, KeyboardInterrupt):
        print("やめました。設定は変えていません。")
        return 1
    except OSError as exc:
        print(f"認可し直せませんでした。yahoo_order.json に書き込めるユーザーで動かしてください（{type(exc).__name__}）。")
        return 1
    return 0


def main(argv=None) -> int:
    """画面に出す内容を、output/rakuten_order/logs/ にも書く。"""
    from amazon_ship_confirm import _open_log, _Tee

    args = list(sys.argv[1:] if argv is None else argv)
    if "--yahoo-auth" in args:  # 人が動かすもの。URL やコードをログに残さない
        return _main_yahoo_auth(args)
    output_dir = ROOT / "output" / "rakuten_order"
    log = _open_log(output_dir / "logs")
    console_out, console_err = sys.stdout, sys.stderr
    sys.stdout = _Tee(console_out, log)
    sys.stderr = _Tee(console_err, log)
    try:
        print(f"start {datetime.now():%Y-%m-%d %H:%M:%S} args {' '.join(args)}")
        code = _main(args, output_dir)
        print(f"exit {code}")
        return code
    finally:
        sys.stdout, sys.stderr = console_out, console_err
        if log is not None:
            log.close()


def _main(args: list[str], output_dir: Path) -> int:
    from amazon_ship_confirm import _public_reason

    try:
        opts = parse_args(args)
    except SystemExit as exc:
        print(exc.code)
        return 1
    now = datetime.now().replace(microsecond=0)
    if opts["steps"] == [STEP_MEMO]:
        return _main_memo(opts, output_dir, now)
    try:
        from business_day import closed_reason, is_company_closed

        reason = closed_reason(now.date(), is_company_closed)
    except (Exception, SystemExit) as exc:
        reason = None
        print(f"休業日を読めませんでした。続けます: {_public_reason(exc)}")
    if reason and not opts["order"]:
        print(f"休業日（{reason}）のため何もしません")
        return 0
    lock = Lock(output_dir / "run.lock")
    if not lock.acquire():
        print("前の回がまだ動いているため、何もせず終わります")
        return 0
    try:
        results = _run_stores(opts, output_dir, now)
    finally:
        lock.release()
    _notify(results, opts["dry_run"], output_dir, now)
    return 1 if any(r.stopped for r in results) else 0


def _memo_queue(dry_run: bool):
    from rms_memo_queue import MemoQueue, db_path, load_jobs

    db = db_path(ROOT)
    return MemoQueue(db, load_jobs(db), dry_run=dry_run)


def _main_memo(opts: dict, output_dir: Path, now: datetime) -> int:
    """--only memo。送る待ちが無ければ、RMS・基幹・Chatwork のどれにもつながずに終わる。休業日も動く。"""
    from amazon_ship_confirm import _public_reason

    try:
        memos = _memo_queue(opts["dry_run"])
    except Exception as exc:  # noqa: BLE001
        print(f"注残警告の一覧を読めませんでした: {_public_reason(exc)}")
        return 1
    stores = [get_store(n) for n in opts["stores"] if get_store(n).kind == "rakuten"]
    stores = [s for s in stores if memos.for_prefix(s.order_prefix)]
    if not stores:
        print("送る待ちはありません")
        return 0
    lock = Lock(output_dir / "run.lock")
    if not lock.acquire():
        print("ほかの回が動いているため、何もせず終わります（次の回で送ります）")
        return 0
    stamp = now.strftime("%Y%m%d_%H%M%S")
    results: list[StoreResult] = []
    try:
        for store in stores:
            try:
                from rakuten_rms import Rms, load_secret

                secret = load_secret(store.secret_file)
                rms = Rms(secret["service_secret"], secret["license_key"])
                results.append(run_memo_only(store, rms, memos, now=now, order=opts["order"], dry_run=opts["dry_run"],
                                             audit_path=output_dir / store.name / f"audit_memo_{stamp}.csv"))
            except (Exception, SystemExit) as exc:  # 1 店舗の異常でほかの店舗を止めない
                results.append(StoreResult(store.name, store.label, stopped=_public_reason(exc)))
                print(f"stop {store.name} {_public_reason(exc)}")
    finally:
        lock.release()
    _notify(results, opts["dry_run"], output_dir, now)
    return 1 if any(r.stopped for r in results) else 0


def _run_stores(opts: dict, output_dir: Path, now: datetime) -> list[StoreResult]:
    from amazon_ship_confirm import _public_reason

    dry_run = opts["dry_run"]
    stamp = now.strftime("%Y%m%d_%H%M%S")
    results: list[StoreResult] = []
    connection = writer = None
    try:
        import rakuten_source as source

        config = source.load_config()
        connection = source.connect(config)
        cursor = connection.cursor()
    except (Exception, SystemExit) as exc:
        reason = "PandoraDB に接続できません: " + _public_reason(exc)
        return [StoreResult(n, get_store(n).label, stopped=reason) for n in opts["stores"]]

    memos = None
    if STEP_MEMO in opts["steps"]:
        try:
            memos = _memo_queue(dry_run)
        except Exception as exc:  # noqa: BLE001  注残警告のメモが読めなくても、注文の更新は続ける
            print(f"注残警告の一覧を読めませんでした。メモは送らずに続けます: {_public_reason(exc)}")

    def tt200(number: str) -> None:
        nonlocal writer
        if writer is None:
            writer = source.connect(config, readonly=False)
        source.write_tt200(writer, number, datetime.now())

    try:
        for name in opts["stores"]:
            store = get_store(name)
            store_dir = output_dir / store.name
            records = Records(store_dir / "sent.csv", dry_run=dry_run)
            audit = store_dir / f"audit_{stamp}.csv"
            kikan = Kikan(cursor, store.customer_cd, now.date())
            try:
                if store.kind == "rakuten":
                    from rakuten_rms import Rms, load_secret

                    secret = load_secret(store.secret_file)
                    rms = Rms(secret["service_secret"], secret["license_key"])
                    results.append(run_rakuten(store, rms, kikan, records, now=now, steps=opts["steps"],
                                               order=opts["order"], dry_run=dry_run, audit_path=audit,
                                               write_tt200=None if dry_run else tt200, memos=memos))
                else:
                    from yahoo_orders import Yahoo, auth_warning, load_config

                    yconfig, ypath = load_config()
                    api = Yahoo(yconfig, ypath)
                    steps = [s for s in opts["steps"] if s not in ("thanks", STEP_MEMO)]
                    result = run_yahoo(store, api, kikan, records, now=now, steps=steps,
                                       order=opts["order"], dry_run=dry_run, audit_path=audit)
                    if not result.stopped:  # 止まったときは、その理由に直し方が出る
                        result.auth_warning = auth_warning(yconfig, api.key_status, now)
                    results.append(result)
            except (Exception, SystemExit) as exc:  # 1 店舗の異常でほかの店舗を止めない
                results.append(StoreResult(store.name, store.label, stopped=_public_reason(exc)))
                print(f"stop {store.name} {_public_reason(exc)}")
    finally:
        for c in (connection, writer):
            if c is not None:
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
    return results


def _notify(results: list[StoreResult], dry_run: bool, output_dir: Path, now: datetime) -> None:
    from amazon_ship_confirm import _public_reason, deliver
    from rakuten_order_notify import DailyState, build_notices

    try:
        state = DailyState(output_dir / "notify_state.json")
        notices = []
        for r in results:
            notices += build_notices(r, now=now, state=state, dry_run=dry_run)
        deliver(notices, dry_run=dry_run, output_dir=output_dir, post=_post)
        if not dry_run:
            state.save()
    except (Exception, SystemExit) as exc:  # 通知の失敗で、更新の結果（終了コード）は変えない
        print(f"通知を作れませんでした: {_public_reason(exc)}")


def _post(notice: dict) -> None:
    """Amazon・メルカリの出荷通知と同じ部屋に送る（計画の確認事項。導入前に決める）。"""
    from notify_chatwork import load_config, post_chatwork
    from secrets_dir import config_path

    post_chatwork(load_config(config_path("chatwork_ship.json")), notice)


if __name__ == "__main__":
    raise SystemExit(main())
