"""Order, return and listing reports for the dashboard API, built on raw Open Platform responses.

Like ``ads_summary``, the module never talks to the network itself. Callers inject
``execute``, an async callback ``(api_name, request) -> raw Shopee payload`` already
bound to one shop, and ``shop``, the ``{"shop_id", "shop_name"}`` pair copied into every row.

Definitions:

* date: the day the order (or return request) was created, in WIB.
* created: every order, including unpaid ones.
* paid: orders that were paid, including ones cancelled or returned afterwards.
* gmv: ``model_discounted_price * model_quantity_purchased`` over the order's items, in whole
  rupiah: the product subtotal after seller discount, before shipping and platform vouchers.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable

ORDER_LIST_API = "v2.order.get_order_list"
ORDER_DETAIL_API = "v2.order.get_order_detail"
RETURN_LIST_API = "v2.returns.get_return_list"
ITEM_LIST_API = "v2.product.get_item_list"
ITEM_BASE_INFO_API = "v2.product.get_item_base_info"
MODEL_LIST_API = "v2.product.get_model_list"

WIB = timezone(timedelta(hours=7))
MAX_RANGE_DAYS = 92
WINDOW_DAYS = 15      # longest create-time range get_order_list and get_return_list accept
PAGE_SIZE = 100
DETAIL_BATCH = 50     # most order_sn per get_order_detail and item_id per get_item_base_info
ORDER_COUNTS = ("orders_created", "gmv_created", "orders_paid", "gmv_paid", "orders_cancelled", "gmv_cancelled",
                "orders_completed", "gmv_completed", "items_sold")
# Everything a seller can still see in the product list; deleted items are left out.
ITEM_STATUSES = ["NORMAL", "UNLIST", "BANNED", "REVIEWING"]

Execute = Callable[[str, dict[str, Any]], Awaitable[Any]]


class ReportError(Exception):
    """Invalid range, or an error answered by Shopee. The message is safe to show."""


def parse_range(start: str | None, end: str | None) -> tuple[date, date]:
    try:
        d_from = date.fromisoformat(start or "")
        d_to = date.fromisoformat(end or "")
    except ValueError:
        raise ReportError("from and to must be dates in YYYY-MM-DD format.") from None
    if d_to < d_from:
        raise ReportError("to must be on or after from.")
    if (d_to - d_from).days + 1 > MAX_RANGE_DAYS:
        raise ReportError(f"The range may cover at most {MAX_RANGE_DAYS} days.")
    return d_from, d_to


def windows(d_from: date, d_to: date) -> list[tuple[int, int]]:
    """Inclusive ``(time_from, time_to)`` pairs of at most 15 days covering the WIB days d_from..d_to."""
    start = int(datetime.combine(d_from, time.min, WIB).timestamp())
    end = int(datetime.combine(d_to + timedelta(days=1), time.min, WIB).timestamp())
    step = WINDOW_DAYS * 86400
    return [(time_from, min(time_from + step, end) - 1) for time_from in range(start, end, step)]


def _day(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, WIB).date().isoformat()


async def _call(execute: Execute, api_name: str, request: dict) -> dict:
    payload = await execute(api_name, request)
    if payload.get("error"):
        raise ReportError(f"{api_name}: {payload['error']}: {payload.get('message', '')}")
    return payload["response"]


def _sorted(buckets: dict) -> list[dict]:
    return [buckets[key] for key in sorted(buckets)]


# ---------------------------------------------------------------------- orders

async def orders_daily(execute: Execute, shop: dict, d_from: date, d_to: date) -> dict:
    rows: dict = {}
    skus: dict = {}
    reasons: dict = {}
    for time_from, time_to in windows(d_from, d_to):
        cursor = ""
        while True:
            request = {"time_range_field": "create_time", "time_from": time_from, "time_to": time_to,
                       "page_size": PAGE_SIZE}
            if cursor:
                request["cursor"] = cursor
            page = await _call(execute, ORDER_LIST_API, request)
            order_sns = [order["order_sn"] for order in page.get("order_list", [])]
            for index in range(0, len(order_sns), DETAIL_BATCH):
                detail = await _call(execute, ORDER_DETAIL_API, {
                    "order_sn_list": ",".join(order_sns[index:index + DETAIL_BATCH]),
                    "response_optional_fields": "item_list,pay_time,cancel_reason"})
                for order in detail["order_list"]:
                    _add_order(shop, order, rows, skus, reasons)
            if not page.get("more"):
                break
            cursor = page["next_cursor"]
    return {"rows": _sorted(rows), "skus": _sorted(skus), "cancel_reasons": _sorted(reasons)}


def _add_order(shop: dict, order: dict, rows: dict, skus: dict, reasons: dict) -> None:
    day = _day(order["create_time"])
    status = order["order_status"]
    # A COD order is confirmed without a payment, so pay_time alone would leave it out.
    paid = bool(order.get("pay_time")) or status not in ("UNPAID", "CANCELLED")
    lines = [(item, round(item["model_discounted_price"] * item["model_quantity_purchased"]))
             for item in order["item_list"]]
    gmv = sum(amount for _, amount in lines)

    row = rows.setdefault(day, {**shop, "date": day, "channel": "", **dict.fromkeys(ORDER_COUNTS, 0)})
    row["orders_created"] += 1
    row["gmv_created"] += gmv
    if status == "CANCELLED":
        row["orders_cancelled"] += 1
        row["gmv_cancelled"] += gmv
        reason = order.get("cancel_reason") or ""
        bucket = reasons.setdefault((day, reason), {**shop, "date": day, "reason": reason, "orders": 0})
        bucket["orders"] += 1
    if status == "COMPLETED":
        row["orders_completed"] += 1
        row["gmv_completed"] += gmv
    if not paid:
        return
    row["orders_paid"] += 1
    row["gmv_paid"] += gmv
    for item, amount in lines:
        quantity = item["model_quantity_purchased"]
        row["items_sold"] += quantity
        # Same rule as Shopee's own reports: the variant SKU, or the parent SKU when the product has no variants.
        sku = item.get("model_sku") or item.get("item_sku") or ""
        bucket = skus.setdefault((day, sku), {**shop, "date": day, "sku": sku, "product": item["item_name"],
                                              "qty": 0, "gmv": 0})
        bucket["qty"] += quantity
        bucket["gmv"] += amount


# --------------------------------------------------------------------- returns

async def returns(execute: Execute, shop: dict, d_from: date, d_to: date) -> dict:
    rows: dict = {}
    skus: dict = {}
    reasons: dict = {}
    # Shopee does not say whether page_no counts from 0 or 1; a first page answered twice must not count twice.
    seen: set[str] = set()
    for time_from, time_to in windows(d_from, d_to):
        page_no = 0
        while True:
            page = await _call(execute, RETURN_LIST_API, {
                "page_no": str(page_no), "page_size": str(PAGE_SIZE),
                "create_time_from": time_from, "create_time_to": time_to})
            for entry in page.get("return", []):
                # A request the buyer withdrew is not a return.
                if entry["return_sn"] in seen or entry["status"] == "CANCELLED":
                    continue
                seen.add(entry["return_sn"])
                day = _day(entry["create_time"])
                row = rows.setdefault(day, {**shop, "date": day, "returns": 0, "refund_amount": 0})
                row["returns"] += 1
                row["refund_amount"] += round(entry["refund_amount"])
                reason = entry.get("reason") or ""
                bucket = reasons.setdefault((day, reason), {**shop, "date": day, "reason": reason, "returns": 0})
                bucket["returns"] += 1
                for item in entry["item"]:
                    sku = item.get("variation_sku") or item.get("item_sku") or ""
                    bucket = skus.setdefault((day, sku), {**shop, "date": day, "sku": sku, "product": item["name"],
                                                          "qty": 0})
                    bucket["qty"] += item["amount"]
            if not page.get("more"):
                break
            page_no += 1
    return {"rows": _sorted(rows), "skus": _sorted(skus), "reasons": _sorted(reasons)}


# -------------------------------------------------------------------- products

async def products(execute: Execute, shop: dict) -> dict:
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
                    rows.append(_listing(shop, item, item, model_id="", sku=item.get("item_sku") or "", variant=""))
                    continue
                models = await _call(execute, MODEL_LIST_API, {"item_id": str(item["item_id"])})
                for model in models["model"]:
                    variant = ", ".join(tier["option_list"][option]["option"]
                                        for tier, option in zip(models["tier_variation"], model["tier_index"]))
                    rows.append(_listing(shop, item, model, model_id=str(model["model_id"]),
                                         sku=model.get("model_sku") or item.get("item_sku") or "", variant=variant))
        if not page.get("has_next_page"):
            break
        offset = page["next_offset"]
    return {"rows": rows}


def _listing(shop: dict, item: dict, priced: dict, *, model_id: str, sku: str, variant: str) -> dict:
    """One row; ``priced`` is the model, or the item itself when it has no variants."""
    return {**shop, "item_id": str(item["item_id"]), "model_id": model_id, "sku": sku, "name": item["item_name"],
            "variant": variant, "price": priced["price_info"][0]["current_price"],
            "stock": priced["stock_info_v2"]["summary_info"]["total_available_stock"],
            "status": item["item_status"]}
