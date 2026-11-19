"""Poller behind ``shopee-mcp-http sync``: copies orders, returns, listings and ads of the live shops into the store file.

Per shop:

* orders and returns: the first run loads 90 days by creation time in 15-day windows and saves its position
  after every window, so a run that stops half-way continues there. Later runs ask for everything whose
  update time is after the saved cursor (minus an overlap), which also brings in late status changes.
* listings: replaced as a whole, at most every six hours.
* ads: daily CPC ads performance, at most every six hours. The first run loads 90 days, later runs the
  last 7 days up to yesterday, because Shopee keeps correcting recent days. A failure here does not stop
  the orders of the shop, and the other way round.

The module never talks to the network itself: ``execute`` is an async callback
``(api_name, request) -> raw Shopee payload`` already bound to one shop.
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable

from .ads_summary import summarize_ads
from .credentials import CredentialError
from .store_reports import StoreDB
from .transport import TransportError

logger = logging.getLogger("shopee_mcp.store_sync")

ORDER_LIST_API = "v2.order.get_order_list"
ORDER_DETAIL_API = "v2.order.get_order_detail"
RETURN_LIST_API = "v2.returns.get_return_list"
ITEM_LIST_API = "v2.product.get_item_list"
ITEM_BASE_INFO_API = "v2.product.get_item_base_info"
MODEL_LIST_API = "v2.product.get_model_list"

WIB = timezone(timedelta(hours=7))
BACKFILL_DAYS = 90
WINDOW = 15 * 86400   # longest time range get_order_list and get_return_list accept
OVERLAP = 600         # a later run re-reads the last ten minutes: Shopee's lists can lag behind a change
PRODUCTS_EVERY = 6 * 3600
PAGE_SIZE = 100
DETAIL_BATCH = 50     # most order_sn per get_order_detail and item_id per get_item_base_info
# Everything a seller can still see in the product list; deleted items are left out.
ITEM_STATUSES = ["NORMAL", "UNLIST", "BANNED", "REVIEWING"]
ADS_EVERY = 6 * 3600
ADS_BACKFILL_DAYS = 90
ADS_REFRESH_DAYS = 7

Execute = Callable[[str, dict[str, Any]], Awaitable[Any]]
# (time field, time_from, time_to): fetch one window and save it.
FetchWindow = Callable[[str, int, int], Awaitable[None]]


class SyncError(Exception):
    """An error answered by Shopee. The message is safe to show."""


async def _call(execute: Execute, api_name: str, request: dict) -> dict:
    payload = await execute(api_name, request)
    if payload.get("error"):
        raise SyncError(f"{api_name}: {payload['error']}: {payload.get('message', '')}")
    return payload["response"]


def _day(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, WIB).date().isoformat()


def _lines(pairs) -> list[dict]:
    """One line per seller SKU from ``(sku, product, qty, gmv)`` tuples."""
    lines: dict[str, dict] = {}
    for sku, product, qty, gmv in pairs:
        line = lines.setdefault(sku, {"sku": sku, "product": product, "qty": 0, "gmv": 0})
        line["qty"] += qty
        line["gmv"] += gmv
    return list(lines.values())


async def _sync_changes(db: StoreDB, shop_id: str, name: str, now: int, fetch: FetchWindow) -> None:
    """``name`` is "orders" or "returns": the prefix of its two sync_state columns."""
    backfill, cursor = f"{name}_backfill", f"{name}_cursor"
    state = db.state(shop_id)
    if state[cursor] is None:
        first_day = datetime.fromtimestamp(now, WIB).replace(hour=0, minute=0, second=0, microsecond=0)
        state[backfill] = int((first_day - timedelta(days=BACKFILL_DAYS)).timestamp())
        # Whatever is created or changes while the backfill runs is fetched afterwards, from this cursor.
        state[cursor] = now
        db.set_state(shop_id, **{backfill: state[backfill], cursor: now})
    while state[backfill] is not None:
        time_to = min(state[backfill] + WINDOW - 1, state[cursor])
        await fetch("create_time", state[backfill], time_to)
        state[backfill] = time_to + 1 if time_to + 1 < state[cursor] else None
        db.set_state(shop_id, **{backfill: state[backfill]})
    while state[cursor] < now:
        time_from = state[cursor] - OVERLAP
        time_to = min(time_from + WINDOW - 1, now)
        await fetch("update_time", time_from, time_to)
        state[cursor] = time_to
        db.set_state(shop_id, **{cursor: time_to})


# ---------------------------------------------------------------------- orders

def _order(order: dict) -> dict:
    status = order["order_status"]
    lines = _lines((
        # Same rule as Shopee's own reports: the variant SKU, or the parent SKU when the product has no variants.
        item.get("model_sku") or item.get("item_sku") or "", item["item_name"], item["model_quantity_purchased"],
        round(item["model_discounted_price"] * item["model_quantity_purchased"])) for item in order["item_list"])
    return {"order_sn": order["order_sn"], "day": _day(order["create_time"]), "status": status,
            # A COD order is confirmed without a payment, so pay_time alone would leave it out.
            "paid": int(bool(order.get("pay_time")) or status not in ("UNPAID", "CANCELLED")),
            "gmv": sum(line["gmv"] for line in lines), "items": sum(line["qty"] for line in lines),
            "cancel_reason": order.get("cancel_reason") or "", "update_time": order["update_time"], "lines": lines}


async def _fetch_orders(execute: Execute, db: StoreDB, shop_id: str, field: str, time_from: int, time_to: int) -> None:
    cursor = ""
    while True:
        request = {"time_range_field": field, "time_from": time_from, "time_to": time_to, "page_size": PAGE_SIZE}
        if cursor:
            request["cursor"] = cursor
        page = await _call(execute, ORDER_LIST_API, request)
        # Shopee leaves "order_list" out when the window is empty.
        order_sns = [order["order_sn"] for order in page.get("order_list", [])]
        for index in range(0, len(order_sns), DETAIL_BATCH):
            detail = await _call(execute, ORDER_DETAIL_API, {
                "order_sn_list": ",".join(order_sns[index:index + DETAIL_BATCH]),
                "response_optional_fields": "item_list,pay_time,cancel_reason"})
            db.save_orders(shop_id, [_order(order) for order in detail["order_list"]])
        if not page.get("more"):
            return
        cursor = page["next_cursor"]


# --------------------------------------------------------------------- returns

def _return(entry: dict) -> dict:
    return {"return_sn": entry["return_sn"], "day": _day(entry["create_time"]), "status": entry["status"],
            "refund_amount": round(entry["refund_amount"]), "reason": entry.get("reason") or "",
            "update_time": entry["update_time"],
            "lines": _lines((item.get("variation_sku") or item.get("item_sku") or "", item["name"], item["amount"], 0)
                            for item in entry["item"])}


async def _fetch_returns(execute: Execute, db: StoreDB, shop_id: str, field: str, time_from: int, time_to: int) -> None:
    # Shopee does not say whether page_no counts from 0 or 1. Starting at 0 can only answer the first
    # page twice, and a return saved twice is still one row.
    page_no = 0
    while True:
        page = await _call(execute, RETURN_LIST_API, {"page_no": str(page_no), "page_size": str(PAGE_SIZE),
                                                      f"{field}_from": time_from, f"{field}_to": time_to})
        db.save_returns(shop_id, [_return(entry) for entry in page.get("return", [])])
        if not page.get("more"):
            return
        page_no += 1


# -------------------------------------------------------------------- products

async def _fetch_products(execute: Execute) -> list[dict]:
    rows = []
    offset = 0
    while True:
        page = await _call(execute, ITEM_LIST_API, {"offset": offset, "page_size": PAGE_SIZE,
                                                    "item_status": ITEM_STATUSES})
        # Shopee leaves "item" out entirely when nothing matches.
        item_ids = [str(item["item_id"]) for item in page.get("item", [])]
        for index in range(0, len(item_ids), DETAIL_BATCH):
            info = await _call(execute, ITEM_BASE_INFO_API, {"item_id_list": item_ids[index:index + DETAIL_BATCH]})
            for item in info["item_list"]:
                if not item["has_model"]:
                    rows.append(_listing(item, item, model_id="", sku=item.get("item_sku") or "", variant=""))
                    continue
                models = await _call(execute, MODEL_LIST_API, {"item_id": str(item["item_id"])})
                for model in models["model"]:
                    variant = ", ".join(tier["option_list"][option]["option"]
                                        for tier, option in zip(models["tier_variation"], model["tier_index"]))
                    rows.append(_listing(item, model, model_id=str(model["model_id"]),
                                         sku=model.get("model_sku") or item.get("item_sku") or "", variant=variant))
        if not page.get("has_next_page"):
            return rows
        offset = page["next_offset"]


def _listing(item: dict, priced: dict, *, model_id: str, sku: str, variant: str) -> dict:
    """One row; ``priced`` is the model, or the item itself when it has no variants."""
    return {"item_id": str(item["item_id"]), "model_id": model_id, "sku": sku, "name": item["item_name"],
            "variant": variant, "price": priced["price_info"][0]["current_price"],
            "stock": priced["stock_info_v2"]["summary_info"]["total_available_stock"],
            "status": item["item_status"]}


# ------------------------------------------------------------------------- ads

def _ads_row(row: dict) -> dict:
    metrics = row["metrics"]

    def money(name):
        return round(Decimal(metrics[name])) if name in metrics else None
    return {"day": datetime.strptime(row["date"], "%d-%m-%Y").date().isoformat(),
            "expense": money("expense"), "impressions": metrics.get("impression"), "clicks": metrics.get("clicks"),
            "orders": metrics.get("broad_order"), "gmv": money("broad_gmv"),
            "direct_orders": metrics.get("direct_order"), "direct_gmv": money("direct_gmv")}


async def sync_ads(execute: Execute, db: StoreDB, shop_id: str, now: int) -> None:
    last = db.ads_state(shop_id)["synced_at"]
    if last is not None and now - last < ADS_EVERY:
        return
    yesterday = datetime.fromtimestamp(now, WIB).date() - timedelta(days=1)
    start = yesterday - timedelta(days=(ADS_BACKFILL_DAYS if last is None else ADS_REFRESH_DAYS) - 1)
    summary = await summarize_ads(execute, start.strftime("%d-%m-%Y"), yesterday.strftime("%d-%m-%Y"),
                                  include_balance=False, include_raw=False)
    db.save_ads(shop_id, [_ads_row(row) for row in summary["rows"]])
    # A day without any row is a day without ads. Only days whose call or rows failed are retried next run.
    if summary["failed_dates"]:
        issue = next(issue for issue in summary["issues"] if issue["kind"] != "missing_dates")
        raise SyncError(f"ads: {issue['detail']}")
    db.set_ads_state(shop_id, synced_at=now, error=None)


# ------------------------------------------------------------------------ run

async def sync_shop(execute: Execute, db: StoreDB, shop_id: str, now: int) -> None:
    async def orders(field, time_from, time_to):
        await _fetch_orders(execute, db, shop_id, field, time_from, time_to)

    async def returns(field, time_from, time_to):
        await _fetch_returns(execute, db, shop_id, field, time_from, time_to)

    await _sync_changes(db, shop_id, "orders", now, orders)
    await _sync_changes(db, shop_id, "returns", now, returns)
    if now - (db.state(shop_id)["products_synced_at"] or 0) >= PRODUCTS_EVERY:
        db.replace_products(shop_id, await _fetch_products(execute), now)


async def sync_all(service, registry, db: StoreDB, clock: Callable[[], float] = time.time) -> int:
    """Sync every live shop, one after another. Returns how many failed; each failure is kept in sync_state."""
    failed = 0
    for alias in registry.aliases:
        snapshot = registry.store(alias).snapshot("shop")
        if snapshot.env != "production":
            continue
        shop_id = str(snapshot.subject_id)

        async def execute(api_name, request, alias=alias):
            return await service._execute_read(alias, api_name, request)
        try:
            await sync_ads(execute, db, shop_id, int(clock()))
        except Exception as error:
            text = str(error) if isinstance(error, SyncError) else f"request_failed: {type(error).__name__}"
            db.set_ads_state(shop_id, synced_at=db.ads_state(shop_id)["synced_at"], error=text)
            logger.warning("ads sync failed for shop %s: %s", alias, text)
        try:
            await sync_shop(execute, db, shop_id, int(clock()))
        except (SyncError, TransportError, CredentialError) as error:
            text = str(error)
        except Exception as error:
            # Only the type: the text of an unexpected exception is never stored or sent out.
            text = f"request_failed: {type(error).__name__}"
        else:
            db.set_state(shop_id, synced_at=int(clock()), error=None)
            logger.info("store sync finished for shop %s", alias)
            continue
        failed += 1
        db.state(shop_id)   # the row may not exist yet when the very first call failed
        db.set_state(shop_id, error=text)
        logger.warning("store sync failed for shop %s: %s", alias, text)
    return failed
