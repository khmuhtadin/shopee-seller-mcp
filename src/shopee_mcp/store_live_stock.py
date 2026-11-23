"""Read-only live stock behind ``GET /api/dashboard/live-stock``.

``fetch_live_stock`` asks Shopee right now for the available stock of items: ``v2.product.get_item_base_info``
once for all of them, then ``v2.product.get_model_list`` for each item with variants. Like ``store_sync`` it
never talks to the network itself: ``execute`` is an async callback ``(api_name, request) -> raw Shopee payload``
already bound to one shop. Items Shopee no longer knows are absent from the answer. An item without variants
has model_id ``""``, as in the products table.
"""
from __future__ import annotations

import asyncio

from .store_sync import ITEM_BASE_INFO_API, MODEL_LIST_API, _call

MAX_ITEMS = 50


def _stock(entry: dict) -> int:
    return entry["stock_info_v2"]["summary_info"]["total_available_stock"]


async def _model_rows(execute, item_id: str) -> list[dict]:
    listed = await _call(execute, MODEL_LIST_API, {"item_id": item_id})
    return [{"item_id": item_id, "model_id": str(model["model_id"]), "stock": _stock(model)} for model in listed["model"]]


async def fetch_live_stock(execute, item_ids: list[str]) -> list[dict]:
    info = await _call(execute, ITEM_BASE_INFO_API, {"item_id_list": item_ids})
    items = info.get("item_list", [])
    plain = [{"item_id": str(item["item_id"]), "model_id": "", "stock": _stock(item)} for item in items if not item["has_model"]]
    variants = await asyncio.gather(*[_model_rows(execute, str(item["item_id"])) for item in items if item["has_model"]])
    return plain + [row for rows in variants for row in rows]
