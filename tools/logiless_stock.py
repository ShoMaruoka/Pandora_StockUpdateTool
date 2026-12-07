"""ロジレスのフリー在庫を全件取る。フリー在庫0も含める。

認可・トークン更新・GET は logiless_api.py の共通部を使う。
"""
from __future__ import annotations

from urllib.parse import urlencode

from logiless_api import api_get, get_with_retry, load_store, refresh_access_token, refresh_if_needed

PAGE_LIMIT = 100


def items_to_stock(items: list[dict], total_count: int) -> dict[str, int]:
    stock: dict[str, int] = {}
    for item in items:
        article = item.get("article") or {}
        code = str(article.get("code") or "").strip()
        if not code:
            continue
        if code in stock:
            raise ValueError(f"商品コードが重複しています: {code}")
        stock[code] = int(item.get("free") or 0)
    if len(stock) != total_count:
        raise ValueError(f"件数が一致しません。API {total_count} 件、取得 {len(stock)} 件")
    return stock


def page_path(page: int) -> str:
    query = urlencode({"limit": PAGE_LIMIT, "page": page, "min_free": 0, "layer": "Article"})
    return "/logical_inventory_summaries?" + query


def fetch_free_stock(store: dict, api_get, refresh, now: float | None = None) -> dict[str, int]:
    refresh_if_needed(store, refresh, now)
    page = 1
    items: list[dict] = []
    total = 0
    while True:
        body = get_with_retry(store, page_path(page), api_get, refresh, "在庫取得")
        chunk = body.get("data") or []
        total = int(body.get("total_count") or 0)
        items.extend(chunk)
        if not chunk or len(items) >= total:
            break
        page += 1
    return items_to_stock(items, total)


def fetch_all() -> dict[str, int]:
    return fetch_free_stock(load_store(), api_get, refresh_access_token)
