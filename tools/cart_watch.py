"""カート喪失・利益判定の深夜の取得（Task C5）。読み取りだけ。

出品レポート → 自社の価格・ポイント（JAN で出品した SKU の ASIN も）→ カート状態 → 手数料の見積（LOST の SKU だけ、カート価格で）
の順に Amazon から取り、卸在庫チェックの SQLite（data/wholesale_alert.db）に観測日ごとに残す。判定は朝の wholesale_alert が行う。
- 成功は通知しない（朝の卸在庫チェックで件数を知らせる）。失敗と一部失敗だけ Chatwork に送る
- カートが一部取れなくても、取れた分は残す（取れない ASIN は UNKNOWN）
仕様: docs/カート喪失・利益判定_仕様.md

例:
  py -3 tools/cart_watch.py --dry-run --limit 40
  py -3 tools/cart_watch.py
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import cart_fetch as cf
import cart_store
from alert_files import JST
from cart_profit import match_price
from secrets_dir import app_root, config_path

CHATWORK_FILE = "chatwork_wholesale_alert.json"  # 卸在庫チェックと同じ部屋


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="カート喪失・利益判定の深夜の取得（読み取りだけ）")
    parser.add_argument("--dry-run", action="store_true", help="取るだけで SQLite に保存しない・通知しない")
    parser.add_argument("--limit", type=int, help="出品中の先頭 N SKU だけ（試験用）")
    parser.add_argument("--db", type=Path, help="SQLite のファイル。省略時は data/wholesale_alert.db")
    return parser.parse_args(argv)


class Sources:
    """Amazon と Chatwork。テストでは偽物に差し替える。"""

    def __init__(self) -> None:
        self.store: dict | None = None

    def _store(self) -> dict:
        if self.store is None:
            import amazon_listings as al

            self.store = al._load_store()
            al._access_token(self.store)
            self.store["token_at"] = time.monotonic()  # 途中で取り直すため（cart_fetch.make_caller）
        return self.store

    def listings(self) -> bytes:
        import amazon_report as ar

        report = ar.fetch_report(self._store())
        if report["state"] != "DONE":
            raise SystemExit(f"出品レポートを取れませんでした: {report['state']} {report.get('error', '')}".strip())
        return report["raw"]

    def caller(self):
        store = self._store()
        return cf.make_caller(store), store["seller_id"]

    def notify(self, message: str) -> str:
        from notify_chatwork import load_config, post_chatwork

        path = config_path(CHATWORK_FILE)
        if not path.exists():
            return f"通知の設定（{CHATWORK_FILE}）が無いため、送っていません"
        post_chatwork(load_config(path), {"message": message})
        return "Chatwork に送りました"


def _notify(sources, message: str) -> str:
    try:
        return sources.notify(message)
    except (SystemExit, OSError, ValueError) as exc:
        return "通知できませんでした: " + str(exc.code if isinstance(exc, SystemExit) else exc)


def watch(args: argparse.Namespace, sources, sleep) -> dict:
    """Amazon から取る。保存はしない。"""
    started = time.monotonic()
    listings = [row for row in cf.parse_listings(sources.listings()) if row["active"]]
    if not listings:
        raise SystemExit("出品レポートに出品中の商品がありません")
    if args.limit:
        listings = listings[: args.limit]
    call, seller_id = sources.caller()

    pricing = cf.fetch_pricing([row["sku"] for row in listings], call, sleep=sleep)
    asin_of = {row["sku"]: row["asin"] or (pricing.get(row["sku"]) or {}).get("asin") or "" for row in listings}
    asins = sorted({asin for asin in asin_of.values() if asin})
    summary = cf.fetch_summaries(asins, call, seller_id, sleep=sleep)
    states = summary["states"]

    requests = []
    for row in listings:
        entry = states.get(asin_of[row["sku"]]) or {}
        featured = entry.get("featured")
        if entry.get("state") != "LOST" or not featured:
            continue
        price = match_price(featured["price"], featured["shipping"], (pricing.get(row["sku"]) or {}).get("shipping"))
        if price is not None and price > 0:
            requests.append((row["sku"], price))
    fee_failures: list[str] = []
    fees = cf.fetch_fees(requests, call, sleep=sleep, failures=fee_failures)

    partial = summary["failed_batches"] > 0 or bool(fee_failures)
    counts = {
        "skus": len(listings),
        "asins": len(asins),
        "no_asin": sum(1 for asin in asin_of.values() if not asin),
        "pricing": len(pricing),
        "states": dict(Counter(entry["state"] for entry in states.values())),
        "fees": len(fees),
        "fee_requests": len(requests),
        "failed_batches": summary["failed_batches"],
        "fee_failed_batches": len(fee_failures),
        "aborted": summary["aborted"],
        "minutes": round((time.monotonic() - started) / 60, 1),
    }
    return {"listings": listings, "pricing": pricing, "states": states, "fees": fees, "counts": counts,
            "status": "一部失敗" if partial else "成功", "error": next((e.get("error") for e in states.values() if e.get("error")), None)
            or (("手数料: " + fee_failures[0]) if fee_failures else None)}


def main(argv=None, *, sources=None, now: datetime | None = None, sleep=time.sleep) -> int:
    args = parse_args(argv)
    now = now or datetime.now(JST)
    sources = sources or Sources()
    db = args.db or app_root() / "data" / "wholesale_alert.db"
    obs_date = now.astimezone(JST).date().isoformat()
    label = f"カート取得（深夜）{now:%m/%d}"
    try:
        result = watch(args, sources, sleep)
    except (SystemExit, OSError, ValueError) as exc:
        message = str(exc.code if isinstance(exc, SystemExit) else exc)[:500]
        print("取得できませんでした: " + message, file=sys.stderr)
        if not args.dry_run:
            try:
                cart_store.save_failure(db, started_at=now.isoformat(timespec="seconds"),
                                        finished_at=datetime.now(JST).isoformat(timespec="seconds"),
                                        obs_date=obs_date, error=message)
            except Exception as store_exc:  # 失敗の記録に失敗しても、元の失敗を返す
                print("失敗の記録もできませんでした: " + type(store_exc).__name__, file=sys.stderr)
            print(_notify(sources, f"{label} に失敗しました: {message}\n朝のカート喪失の判定は、前回の観測のまま「更新できませんでした」になります。"), file=sys.stderr)
        return 1

    counts = result["counts"]
    states = counts["states"]
    print(
        f"出品中 {counts['skus']} SKU／ASIN {counts['asins']}（ASIN 不明 {counts['no_asin']}）"
        f"／WON {states.get('WON', 0)}・LOST {states.get('LOST', 0)}・NO_FEATURED {states.get('NO_FEATURED', 0)}"
        f"・UNKNOWN {states.get('UNKNOWN', 0)}／手数料 {counts['fees']}/{counts['fee_requests']}／{counts['minutes']} 分"
    )
    if result["status"] != "成功":  # 原因をログに残す（2026-12-10 の全件試験では残らなかった）
        print(f"失敗した塊: カート {counts['failed_batches']}（中止 {'あり' if counts['aborted'] else 'なし'}）"
              f"・手数料 {counts['fee_failed_batches']}／理由: {result['error'] or '不明'}")
    if args.dry_run:
        print("SQLite に保存していません・通知していません（--dry-run）")
        return 0 if result["status"] == "成功" else 1
    run_id = cart_store.save_watch(
        db, started_at=now.isoformat(timespec="seconds"), finished_at=datetime.now(JST).isoformat(timespec="seconds"),
        obs_date=obs_date, listings=result["listings"], pricing=result["pricing"], states=result["states"],
        fees=result["fees"], counts=counts, status=result["status"],
    )
    print(f"SQLite に保存しました（実行ID {run_id}、観測日 {obs_date}、{result['status']}）")
    if result["status"] != "成功":
        reason = result["error"] or "不明"
        message = (f"{label} は一部失敗しました: カートを取れなかった ASIN {states.get('UNKNOWN', 0)} 件"
                   f"・手数料を取れなかった塊 {counts['fee_failed_batches']}（{reason}）\n"
                   "取れなかった商品は、朝の判定で「判定不明」・「判定不可」になります。")
        print(_notify(sources, message), file=sys.stderr)
        return 1
    return 0


def cli() -> int:
    from wholesale_alert import _logging

    now = datetime.now(JST)
    with _logging(app_root() / "output" / "cart_watch" / "logs", now, "cart_watch"):
        return main(now=now)


if __name__ == "__main__":
    raise SystemExit(cli())
