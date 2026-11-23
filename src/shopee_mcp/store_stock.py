"""Operator stock write behind ``POST /api/dashboard/stock``.

``update_stock`` sets the seller stock of listed items or variants with ``v2.product.update_stock``, one call
per item_id, and copies every accepted quantity into the store file so ``GET /products`` shows it at once.
Like ``store_sync`` it never talks to the network itself: ``execute`` is an async callback
``(api_name, request) -> raw Shopee payload`` already bound to one shop.

An item without variants is addressed by model_id ``"0"`` (or an empty string) here and on the wire; its row
in the store file has model_id ``""``.
"""
from __future__ import annotations

import re

from .store_reports import StoreDB
from .transport import TransportError

UPDATE_STOCK_API = "v2.product.update_stock"
MAX_UPDATES = 50
_ID = re.compile(r"0|[1-9][0-9]*")


class StockInputError(ValueError):
    """Bad request body. The message is safe to show."""


def parse_updates(body) -> tuple[str, list[dict]]:
    """``(shop_id, updates)`` of a request body, each update as ``{item_id, model_id, stock}``."""
    if not isinstance(body, dict) or not isinstance(body.get("shop_id"), str):
        raise StockInputError("shop_id must be a string.")
    updates = body.get("updates")
    if not isinstance(updates, list) or not 1 <= len(updates) <= MAX_UPDATES:
        raise StockInputError(f"updates must hold 1 to {MAX_UPDATES} entries.")
    parsed, seen = [], set()
    for update in updates:
        if not isinstance(update, dict):
            raise StockInputError("Every update must be an object.")
        item_id, model_id, stock = update.get("item_id"), update.get("model_id") or "", update.get("stock")
        if not isinstance(item_id, str) or not _ID.fullmatch(item_id):
            raise StockInputError("item_id must be a numeric string.")
        if not isinstance(model_id, str) or model_id and not _ID.fullmatch(model_id):
            raise StockInputError("model_id must be a numeric string, \"0\" or empty.")
        if type(stock) is not int or stock < 0:
            raise StockInputError("stock must be an integer of 0 or more.")
        if (item_id, model_id) in seen:
            raise StockInputError("Every item_id and model_id may appear once.")
        seen.add((item_id, model_id))
        parsed.append({"item_id": item_id, "model_id": model_id, "stock": stock})
    return body["shop_id"], parsed


def _wire_model(model_id: str) -> str:
    return model_id or "0"


def _stored_model(model_id: str) -> str:
    return "" if model_id == "0" else model_id


def _failure(payload: dict) -> str:
    code, message = payload["error"], payload.get("message", "")
    text = f"{code}: {message}" if message else code
    return f"permission: {text}" if "permission" in code or "auth" in code else text


async def _write_item(execute, item_id: str, updates: list[dict]) -> dict[str, dict]:
    """Result per model_id (as the caller gave it) of one update_stock call."""
    request = {"item_id": item_id, "stock_list": [
        {"model_id": _wire_model(update["model_id"]), "seller_stock": [{"stock": str(update["stock"])}]}
        for update in updates]}
    try:
        payload = await execute(UPDATE_STOCK_API, request)
    except TransportError as error:
        # A write may or may not have reached Shopee; the caller must look before trying again.
        return {update["model_id"]: {"ok": False, "error": f"request_failed: {error.kind}; check the stock before retrying"}
                for update in updates}
    if payload.get("error"):
        return {update["model_id"]: {"ok": False, "error": _failure(payload)} for update in updates}
    response = payload.get("response") or {}
    accepted = {str(entry["model_id"]) for entry in response.get("success_list", [])}
    refused = {str(entry["model_id"]): entry.get("failed_reason") or "rejected by Shopee"
               for entry in response.get("failure_list", [])}
    results = {}
    for update in updates:
        wire = _wire_model(update["model_id"])
        if wire in accepted:
            results[update["model_id"]] = {"ok": True, "stock": update["stock"]}
        else:
            results[update["model_id"]] = {"ok": False, "error": refused.get(wire, "no answer from Shopee for this model")}
    return results


async def update_stock(execute, db: StoreDB, shop_id: str, updates: list[dict]) -> list[dict]:
    """One result per update, in the order given: ``{item_id, model_id, ok, stock | error}``."""
    by_item: dict[str, list[dict]] = {}
    for update in updates:
        by_item.setdefault(update["item_id"], []).append(update)
    outcomes = {}
    for item_id, group in by_item.items():
        for model_id, result in (await _write_item(execute, item_id, group)).items():
            outcomes[(item_id, model_id)] = result
            if result["ok"]:
                db.set_stock(shop_id, item_id, _stored_model(model_id), result["stock"])
    return [{"item_id": update["item_id"], "model_id": update["model_id"], **outcomes[(update["item_id"], update["model_id"])]}
            for update in updates]
