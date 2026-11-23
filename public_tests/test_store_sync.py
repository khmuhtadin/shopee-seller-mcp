"""Offline tests for the store poller (``shopee-mcp-http sync``).

``sync_all`` runs against the real service and ``Transport`` objects backed by ``httpx.MockTransport``;
``Shopee`` below plays the Open Platform and holds the orders, returns and listings of every shop.
"""
import contextlib
import os
import stat
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from shopee_mcp.http_server import create_app, parser
from shopee_mcp.multi_server import MultiShopMCPService
from shopee_mcp.multi_shop import MultiShopRegistry, load_shop_config
from shopee_mcp.policy import Policy
from shopee_mcp.results import ArtifactStore
from shopee_mcp.shop_admin import ShopManager
from shopee_mcp.store_reports import StoreDB
from shopee_mcp.store_sync import OVERLAP, WIB, WINDOW, sync_all
from shopee_mcp.transport import Transport
from test_admin_shops import PARTNERS, base, catalog, clock, write_shops  # noqa: F401
from test_credentials import make_env
from test_dashboard_api import TOKEN
from test_http_server import PUBLIC, client_for, new_store
from test_multi_server import no_sleep

# alias: (shop id, environment). Only production ("live") shops are synced and reported.
SHOPS = {"store-a": (111, "production"), "store-b": (222, "production"), "store-c": (333, "production"),
         "store-test": (999, "sandbox")}
BASE_URLS = {"production": "https://partner.shopeemobile.com",
             "sandbox": "https://openplatform.sandbox.test-stable.shopee.sg"}
RANGE = ("2026-10-01", "2026-10-31")


def wib(day, hour=12, minute=0, second=0):
    return int(datetime(2026, 10, day, hour, minute, second, tzinfo=WIB).timestamp())


NOW = wib(20)                                                                        # first run: 20 Oct, 12:00 WIB
BACKFILL_FROM = int(datetime(2026, 7, 22, tzinfo=WIB).timestamp())                   # 90 days before 20 Oct, 00:00 WIB
BACKFILL_WINDOWS = [(BACKFILL_FROM + index * WINDOW, min(BACKFILL_FROM + (index + 1) * WINDOW - 1, NOW))
                    for index in range(7)]


def line(name, quantity, price, *, model_sku="", item_sku=""):
    return {"item_name": name, "item_sku": item_sku, "model_sku": model_sku, "model_quantity_purchased": quantity,
            "model_discounted_price": price, "model_original_price": price * 2}


def order(order_sn, created, status, items, *, pay_time=None, cancel_reason="", updated=None):
    return {"order_sn": order_sn, "create_time": created, "update_time": updated or created, "order_status": status,
            "pay_time": pay_time, "cancel_reason": cancel_reason, "item_list": items}


def returned(return_sn, created, refund, reason, items, *, status="ACCEPTED", updated=None):
    return {"return_sn": return_sn, "create_time": created, "update_time": updated or created,
            "refund_amount": refund, "reason": reason, "status": status, "item": items}


def priced(price, stock):
    return {"price_info": [{"current_price": price, "original_price": price * 2}],
            "stock_info_v2": {"summary_info": {"total_available_stock": stock, "total_reserved_stock": 1}}}


KAOS = [line("Kaos", 1, 50000, model_sku="SKU-RED")]
MUG = {"item_id": 1001, "item_name": "Mug", "item_sku": "MUG-1", "item_status": "NORMAL", "has_model": False,
       **priced(30000, 12)}
# With variants the item carries no price_info; prices and stock come from get_model_list.
SHIRT = {"item_id": 1002, "item_name": "Kaos", "item_sku": "KAOS", "item_status": "UNLIST", "has_model": True,
         "tier_variation": [{"name": "Warna", "option_list": [{"option": "Merah"}, {"option": "Biru"}]},
                            {"name": "Ukuran", "option_list": [{"option": "M"}, {"option": "L"}]}],
         "model": [{"model_id": 501, "model_sku": "SKU-RED-L", "tier_index": [0, 1], **priced(50000, 3)},
                   {"model_id": 502, "model_sku": "", "tier_index": [1, 0], **priced(55000, 0)}]}


class Shopee:
    """httpx.MockTransport handler. ``fail(shop_id, api, params)`` may answer instead (payload or httpx.Response)."""

    def __init__(self):
        self.orders = {}    # shop_id -> list of orders as get_order_detail returns them
        self.returns = {}   # shop_id -> list of returns as get_return_list returns them
        self.items = {}     # shop_id -> list of items (see MUG and SHIRT)
        self.ads = {}       # shop_id -> list of daily CPC ads rows as get_all_cpc_ads_daily_performance returns them
        self.requests = []  # (shop_id, api, params)
        self.fail = lambda shop_id, api, params: None

    def __call__(self, request):
        params = request.url.params
        shop_id, api = params["shop_id"], request.url.path.rsplit("/", 1)[1]
        self.requests.append((shop_id, api, params))
        answer = self.fail(shop_id, api, params)
        if isinstance(answer, httpx.Response):
            return answer
        if answer is None:
            answer = {"error": "", "message": "", "request_id": "req", "response": getattr(self, api)(shop_id, params)}
        return httpx.Response(200, json=answer)

    def sent(self, api, shop_id="111"):
        return [params for shop, name, params in self.requests if shop == shop_id and name == api]

    def get_order_list(self, shop_id, params):
        field, size, start = params["time_range_field"], int(params["page_size"]), int(params.get("cursor") or 0)
        found = [entry["order_sn"] for entry in self.orders.get(shop_id, [])
                 if int(params["time_from"]) <= entry[field] <= int(params["time_to"])]
        more = start + size < len(found)
        if not found:
            return {"more": False, "next_cursor": ""}       # an empty window has no order_list
        return {"more": more, "next_cursor": str(start + size) if more else "",
                "order_list": [{"order_sn": order_sn} for order_sn in found[start:start + size]]}

    def get_order_detail(self, shop_id, params):
        assert params["response_optional_fields"] == "item_list,pay_time,cancel_reason"
        wanted = params["order_sn_list"].split(",")
        assert len(wanted) <= 50
        return {"order_list": [entry for entry in self.orders[shop_id] if entry["order_sn"] in wanted]}

    def get_return_list(self, shop_id, params):
        field = "create_time" if "create_time_from" in params else "update_time"
        size, start = int(params["page_size"]), int(params["page_no"]) * int(params["page_size"])
        found = [entry for entry in self.returns.get(shop_id, [])
                 if int(params[field + "_from"]) <= entry[field] <= int(params[field + "_to"])]
        return {"more": start + size < len(found), "return": found[start:start + size]}

    def get_item_list(self, shop_id, params):
        assert params.get_list("item_status") == ["NORMAL", "UNLIST", "BANNED", "REVIEWING"]
        items = self.items.get(shop_id, [])
        if not items:
            return {"total_count": 0, "has_next_page": False}      # Shopee omits an empty item array
        return {"item": [{"item_id": item["item_id"]} for item in items], "has_next_page": False}

    def get_item_base_info(self, shop_id, params):
        wanted = params["item_id_list"].split(",")
        return {"item_list": [{key: value for key, value in item.items() if key not in ("tier_variation", "model")}
                              for item in self.items[shop_id] if str(item["item_id"]) in wanted]}

    def get_all_cpc_ads_daily_performance(self, shop_id, params):
        start, end = (datetime.strptime(params[key], "%d-%m-%Y") for key in ("start_date", "end_date"))
        assert start < end
        return [row for row in self.ads.get(shop_id, []) if start <= datetime.strptime(row["date"], "%d-%m-%Y") <= end]

    def get_model_list(self, shop_id, params):
        item = next(item for item in self.items[shop_id] if str(item["item_id"]) == params["item_id"])
        return {"tier_variation": item["tier_variation"], "model": item["model"]}


@contextlib.asynccontextmanager
async def running(base, clock, shopee, aliases=("store-a",), *, store=True):
    """The dashboard app plus ``sync(now)``, both on the same shops and the same store file."""
    envs = {}
    for alias in aliases:
        shop_id, env = SHOPS[alias]
        envs[alias] = base / f"{alias}.env"
        make_env(envs[alias], SHOPEE_ENV=env, SHOPEE_BASE_URL=BASE_URLS[env], SHOPEE_SHOP_ID=str(shop_id),
                 SHOPEE_ACCESS_TOKEN_EXPIRES_AT="4102444800", SHOPEE_REFRESH_TOKEN_EXPIRES_AT="4102444800",
                 SHOPEE_AUTH_EXPIRES_AT="4102444800")
    shops_file = write_shops(base, envs)
    db = StoreDB(base / "store.db")
    async with httpx.AsyncClient(transport=httpx.MockTransport(shopee)) as http:
        registry = MultiShopRegistry(load_shop_config(shops_file), transport_factory=lambda store, **_: Transport(
            store, client=http, sleep=no_sleep))
        service = MultiShopMCPService(catalog(), Policy("multi"), registry, ArtifactStore(base / "artifacts"))
        manager = ShopManager(shops_file, base, PUBLIC, PARTNERS, clock=clock)
        app = create_app(service, new_store(base, clock), PUBLIC, clock=clock, shop_manager=manager,
                         registry=registry, dashboard_token=TOKEN, store_db=db if store else None)

        async def sync(now):
            return await sync_all(service, registry, db, clock=lambda: now)
        async with app.run():
            async with client_for(app, "203.0.113.7") as client:
                yield SimpleNamespace(client=client, db=db, sync=sync, manager=manager)


def windows(requests, prefix="time"):
    return [(int(params[prefix + "_from"]), int(params[prefix + "_to"])) for params in requests]


# ---------------------------------------------------------------------- orders

async def test_first_run_backfills_90_days_then_later_runs_follow_update_time(base, clock):
    shopee = Shopee()
    shopee.orders["111"] = [
        order("A", wib(1, 23, 59, 59), "READY_TO_SHIP", KAOS, pay_time=wib(2, 0, 5)),    # paid the next day
        order("B", wib(2, 0, 0, 0), "UNPAID", KAOS),                                     # 1 Oct 17:00 UTC
    ]
    async with running(base, clock, shopee) as app:
        assert await app.sync(NOW) == 0
        lists = shopee.sent("get_order_list")
        assert {params["time_range_field"] for params in lists} == {"create_time"}
        assert windows(lists) == BACKFILL_WINDOWS and BACKFILL_WINDOWS[-1] == (wib(20, 0), NOW)
        assert all(end - start < WINDOW for start, end in BACKFILL_WINDOWS)
        assert [params["order_sn_list"] for params in shopee.sent("get_order_detail")] == ["A,B"]
        assert [(row["date"], row["orders_created"], row["orders_paid"], row["orders_cancelled"])
                for row in app.db.orders_daily(*RANGE)] == [("2026-10-01", 1, 1, 0), ("2026-10-02", 1, 0, 0)]

        # B is cancelled and C arrives; A does not change and is not asked for again.
        shopee.orders["111"][1] = order("B", wib(2, 0, 0, 0), "CANCELLED", KAOS, cancel_reason="Unpaid Order",
                                        updated=NOW + 300)
        shopee.orders["111"].append(order("C", NOW + 200, "READY_TO_SHIP", KAOS, pay_time=NOW + 250))
        shopee.requests.clear()
        assert await app.sync(NOW + 900) == 0
        (listed,) = shopee.sent("get_order_list")
        assert (listed["time_range_field"], listed["time_from"], listed["time_to"], listed["page_size"]) == (
            "update_time", str(NOW - OVERLAP), str(NOW + 900), "100")
        assert [params["order_sn_list"] for params in shopee.sent("get_order_detail")] == ["B,C"]
        assert [(row["date"], row["orders_created"], row["orders_paid"], row["orders_cancelled"])
                for row in app.db.orders_daily(*RANGE)] == [
            ("2026-10-01", 1, 1, 0), ("2026-10-02", 1, 0, 1), ("2026-10-20", 1, 1, 0)]
        assert app.db.reasons(*RANGE) == [{"shop_id": "111", "kind": "cancel", "reason": "Unpaid Order", "count": 1}]

        # The next run starts where this one ended, minus the overlap.
        shopee.requests.clear()
        assert await app.sync(NOW + 1800) == 0
        assert windows(shopee.sent("get_order_list")) == [(NOW + 900 - OVERLAP, NOW + 1800)]


async def test_a_long_pause_is_caught_up_in_15_day_update_windows(base, clock):
    shopee = Shopee()
    async with running(base, clock, shopee) as app:
        await app.sync(NOW)
        shopee.requests.clear()
        later = NOW + 20 * 86400
        await app.sync(later)
        lists = shopee.sent("get_order_list")
        assert {params["time_range_field"] for params in lists} == {"update_time"}
        first_end = NOW - OVERLAP + WINDOW - 1
        assert windows(lists) == [(NOW - OVERLAP, first_end), (first_end - OVERLAP, later)]
        assert windows(shopee.sent("get_return_list"), "update_time") == windows(lists)


async def test_order_pages_and_detail_batches_of_50(base, clock):
    shopee = Shopee()
    shopee.orders["111"] = [order(f"SN{number:03d}", wib(3), "COMPLETED", KAOS, pay_time=wib(3))
                            for number in range(120)]
    async with running(base, clock, shopee) as app:
        await app.sync(NOW)
        pages = [params for params in shopee.sent("get_order_list") if int(params["time_from"]) <= wib(3)
                 <= int(params["time_to"])]
        assert [params.get("cursor") for params in pages] == [None, "100"]
        batches = [params["order_sn_list"].split(",") for params in shopee.sent("get_order_detail")]
        assert [len(batch) for batch in batches] == [50, 50, 20]
        assert [sn for batch in batches for sn in batch] == [f"SN{number:03d}" for number in range(120)]
        (row,) = app.db.orders_daily(*RANGE)
        assert (row["orders_created"], row["orders_completed"], row["gmv_completed"]) == (120, 120, 6000000)


async def test_paid_cod_cancelled_and_completed_rules(base, clock):
    red = line("Kaos", 2, 50000, model_sku="SKU-RED", item_sku="KAOS")
    mug = line("Mug", 1, 30000, item_sku="MUG-1")            # no variants: Shopee leaves model_sku empty
    shopee = Shopee()
    shopee.orders["111"] = [
        order("UNPAID", wib(1), "UNPAID", [mug]),
        order("PAID", wib(1), "READY_TO_SHIP", [red], pay_time=wib(1)),
        order("COD", wib(1), "SHIPPED", [mug]),                                              # no pay_time yet
        order("DONE", wib(1), "COMPLETED", [red, line("Mug", 3, 30000, item_sku="MUG-1"),
                                            line("Mug", 1, 30000.0, item_sku="MUG-1")], pay_time=wib(1)),
        order("PAID-CANCELLED", wib(1), "CANCELLED", [red], pay_time=wib(1), cancel_reason="Out of Stock"),
        order("NEVER-PAID", wib(1), "CANCELLED", [mug], cancel_reason="Unpaid Order"),
        order("NEVER-PAID-2", wib(1), "CANCELLED", [mug], cancel_reason="Unpaid Order"),
    ]
    async with running(base, clock, shopee) as app:
        await app.sync(NOW)
        assert app.db.orders_daily(*RANGE) == [{
            "shop_id": "111", "date": "2026-10-01", "channel": "",
            "orders_created": 7, "gmv_created": 30000 + 100000 + 30000 + 220000 + 100000 + 30000 + 30000,
            "orders_paid": 4, "gmv_paid": 100000 + 30000 + 220000 + 100000,
            "orders_cancelled": 3, "gmv_cancelled": 100000 + 30000 + 30000,
            "orders_completed": 1, "gmv_completed": 220000,
            "items_sold": 2 + 1 + (2 + 3 + 1) + 2,
        }]
        # Paid orders only, by variant SKU or else the parent SKU; two lines of one SKU in an order are one row.
        assert app.db.sku_sales(*RANGE) == [
            {"shop_id": "111", "sku": "MUG-1", "product": "Mug", "qty": 5, "gmv": 150000, "returned": 0},
            {"shop_id": "111", "sku": "SKU-RED", "product": "Kaos", "qty": 6, "gmv": 300000, "returned": 0},
        ]
        assert app.db.reasons(*RANGE) == [
            {"shop_id": "111", "kind": "cancel", "reason": "Out of Stock", "count": 1},
            {"shop_id": "111", "kind": "cancel", "reason": "Unpaid Order", "count": 2},
        ]
        assert app.db.orders_daily("2026-10-02", "2026-10-31") == []


# --------------------------------------------------------------------- returns

async def test_returns_backfill_then_update_time_and_cancelled_ones_are_left_out(base, clock):
    red = {"name": "Kaos", "item_sku": "KAOS", "variation_sku": "SKU-RED", "amount": 2}
    mug = {"name": "Mug", "item_sku": "MUG-1", "variation_sku": "", "amount": 1}
    shopee = Shopee()
    shopee.orders["111"] = [order("A", wib(1), "COMPLETED", [line("Kaos", 5, 50000, model_sku="SKU-RED")],
                                  pay_time=wib(1))]
    shopee.returns["111"] = [
        returned("R0", wib(1), 50000, "CHANGE_MIND", [red], status="CANCELLED"),
        returned("R1", wib(1, 23, 59, 59), 100000.0, "PHYSICAL_DMG", [red]),
        returned("R2", wib(2, 0, 0, 0), 30000, "NOT_RECEIPT", [mug]),
        returned("R3", wib(2), 80000, "PHYSICAL_DMG", [red, mug], status="REQUESTED"),
    ]
    async with running(base, clock, shopee) as app:
        await app.sync(NOW)
        lists = shopee.sent("get_return_list")
        assert windows(lists, "create_time") == BACKFILL_WINDOWS
        assert all((params["page_no"], params["page_size"]) == ("0", "100") and "update_time_from" not in params
                   for params in lists)
        assert app.db.returns_daily(*RANGE) == [
            {"shop_id": "111", "date": "2026-10-01", "returns": 1, "refund_amount": 100000},
            {"shop_id": "111", "date": "2026-10-02", "returns": 2, "refund_amount": 110000},
        ]
        assert app.db.reasons(*RANGE) == [
            {"shop_id": "111", "kind": "return", "reason": "NOT_RECEIPT", "count": 1},
            {"shop_id": "111", "kind": "return", "reason": "PHYSICAL_DMG", "count": 2},
        ]
        assert app.db.sku_sales(*RANGE) == [
            {"shop_id": "111", "sku": "MUG-1", "product": "Mug", "qty": 0, "gmv": 0, "returned": 2},
            {"shop_id": "111", "sku": "SKU-RED", "product": "Kaos", "qty": 5, "gmv": 250000, "returned": 4},
        ]

        # The buyer withdraws R3: the row is replaced and no longer counted.
        shopee.returns["111"][3] = returned("R3", wib(2), 80000, "PHYSICAL_DMG", [red, mug], status="CANCELLED",
                                            updated=NOW + 60)
        shopee.requests.clear()
        await app.sync(NOW + 900)
        (listed,) = shopee.sent("get_return_list")
        assert (listed["update_time_from"], listed["update_time_to"]) == (str(NOW - OVERLAP), str(NOW + 900))
        assert "create_time_from" not in listed
        assert app.db.returns_daily(*RANGE)[1] == {"shop_id": "111", "date": "2026-10-02", "returns": 1,
                                                   "refund_amount": 30000}
        assert [row["returned"] for row in app.db.sku_sales(*RANGE)] == [1, 2]


async def test_return_pages(base, clock):
    item = {"name": "Kaos", "item_sku": "KAOS", "variation_sku": "", "amount": 1}
    shopee = Shopee()
    shopee.returns["111"] = [returned(f"R{number:03d}", wib(3), 1000, "CHANGE_MIND", [item]) for number in range(120)]
    async with running(base, clock, shopee) as app:
        await app.sync(NOW)
        assert [params["page_no"] for params in shopee.sent("get_return_list")
                if int(params["create_time_from"]) <= wib(3) <= int(params["create_time_to"])] == ["0", "1"]
        assert app.db.returns_daily(*RANGE) == [{"shop_id": "111", "date": "2026-10-03", "returns": 120,
                                                 "refund_amount": 120000}]


# -------------------------------------------------------------------- products

PRODUCT_ROWS = [
    {"item_id": "1002", "model_id": "501", "sku": "SKU-RED-L", "name": "Kaos", "variant": "Merah, L", "price": 50000,
     "stock": 3, "status": "UNLIST"},
    {"item_id": "1002", "model_id": "502", "sku": "KAOS", "name": "Kaos", "variant": "Biru, M", "price": 55000,
     "stock": 0, "status": "UNLIST"},
    {"item_id": "1001", "model_id": "", "sku": "MUG-1", "name": "Mug", "variant": "", "price": 30000, "stock": 12,
     "status": "NORMAL"},
]


async def test_products_are_replaced_at_most_every_six_hours(base, clock):
    shopee = Shopee()
    shopee.items["111"] = [MUG, SHIRT]
    async with running(base, clock, shopee) as app:
        assert app.db.products("111") == {"rows": [], "synced_at": None}
        await app.sync(NOW)
        assert [api for _, api, _ in shopee.requests if "item" in api or "model" in api] == [
            "get_item_list", "get_item_base_info", "get_model_list"]
        assert shopee.sent("get_item_base_info")[0]["item_id_list"] == "1001,1002"
        assert app.db.products("111") == {"rows": PRODUCT_ROWS, "synced_at": NOW}

        shopee.items["111"] = [{**MUG, **priced(35000, 7)}]             # the shirt was deleted
        shopee.requests.clear()
        await app.sync(NOW + 6 * 3600 - 1)
        assert shopee.sent("get_item_list") == []
        assert app.db.products("111") == {"rows": PRODUCT_ROWS, "synced_at": NOW}

        await app.sync(NOW + 6 * 3600)
        assert app.db.products("111") == {"rows": [{**PRODUCT_ROWS[2], "price": 35000, "stock": 7}],
                                          "synced_at": NOW + 6 * 3600}


# ---------------------------------------------------------- failures and state

async def test_a_failing_shop_keeps_its_error_and_the_others_still_sync(base, clock):
    shopee = Shopee()
    for shop_id in ("111", "222", "333", "999"):
        shopee.orders[shop_id] = [order("A", wib(5), "COMPLETED", KAOS, pay_time=wib(5))]

    def fail(shop_id, api, params):
        if shop_id == "222":
            return {"error": "error_permission", "message": "no access", "request_id": "r"}
        if shop_id == "333":
            return httpx.Response(500, text="oops")
    shopee.fail = fail
    async with running(base, clock, shopee, tuple(SHOPS)) as app:
        assert await app.sync(NOW) == 2
        assert {shop_id for shop_id, _, _ in shopee.requests} == {"111", "222", "333"}     # never the sandbox shop
        assert app.db.sync_status() == {
            "111": {"synced_at": NOW, "error": None, "oldest_date": "2026-10-05"},
            "222": {"synced_at": None, "error": "v2.order.get_order_list: error_permission: no access",
                    "oldest_date": None},
            "333": {"synced_at": None, "error": "http_error", "oldest_date": None},
        }

        # Next run: 222 and 333 work again, 111 answers something unexpected.
        def fail(shop_id, api, params):
            if shop_id == "111" and api == "get_order_list":
                return {"error": "", "response": {"more": False, "order_list": [{"sn": "?"}]}}
        shopee.fail = fail
        assert await app.sync(NOW + 900) == 1
        status = app.db.sync_status()
        assert status["111"] == {"synced_at": NOW, "error": "request_failed: KeyError", "oldest_date": "2026-10-05"}
        assert status["222"] == status["333"] == {"synced_at": NOW + 900, "error": None, "oldest_date": "2026-10-05"}
    assert "access-secret" not in str(status) and "partner-secret" not in str(status)


async def test_backfill_resumes_at_the_window_that_failed(base, clock):
    shopee = Shopee()
    shopee.orders["111"] = [order("EARLY", BACKFILL_WINDOWS[0][0] + 5, "COMPLETED", KAOS, pay_time=wib(1)),
                            order("LATE", wib(10), "COMPLETED", KAOS, pay_time=wib(10))]
    third = str(BACKFILL_WINDOWS[2][0])
    shopee.fail = lambda shop_id, api, params: (httpx.Response(500, text="oops")
                                                if params.get("time_from") == third else None)
    async with running(base, clock, shopee) as app:
        assert await app.sync(NOW) == 1
        assert windows(shopee.sent("get_order_list")) == BACKFILL_WINDOWS[:3]
        assert shopee.sent("get_return_list") == []                 # the shop's run stopped at the failure
        state = app.db.state("111")
        assert (state["orders_backfill"], state["orders_cursor"], state["synced_at"], state["error"]) == (
            BACKFILL_WINDOWS[2][0], NOW, None, "http_error")
        assert [row["date"] for row in app.db.orders_daily("2026-07-01", "2026-10-31")] == ["2026-07-22"]

        shopee.fail = lambda shop_id, api, params: None
        shopee.requests.clear()
        assert await app.sync(NOW + 900) == 0
        lists = shopee.sent("get_order_list")
        # The two finished windows are not loaded again; changes since the first run started follow.
        assert windows(lists) == BACKFILL_WINDOWS[2:] + [(NOW - OVERLAP, NOW + 900)]
        assert [params["time_range_field"] for params in lists] == ["create_time"] * 5 + ["update_time"]
        assert [row["date"] for row in app.db.orders_daily("2026-07-01", "2026-10-31")] == ["2026-07-22", "2026-10-10"]
        state = app.db.state("111")
        assert (state["orders_backfill"], state["orders_cursor"], state["synced_at"], state["error"]) == (
            None, NOW + 900, NOW + 900, None)


async def test_backfill_ending_exactly_at_midnight_has_no_empty_window(base, clock):
    shopee = Shopee()
    async with running(base, clock, shopee) as app:
        assert await app.sync(wib(20, 0)) == 0
        assert windows(shopee.sent("get_order_list")) == [(start, start + WINDOW - 1)
                                                          for start, _ in BACKFILL_WINDOWS[:6]]


# ------------------------------------------------------------------ file, CLI

def test_store_file_is_owner_only_and_reopens(base):
    path = base / "store.db"
    StoreDB(path).save_orders("111", [{"order_sn": "A", "day": "2026-10-01", "status": "COMPLETED", "paid": 1,
                                       "gmv": 1000, "items": 1, "cancel_reason": "", "update_time": 1, "lines": []}])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert len(StoreDB(path).orders_daily(*RANGE)) == 1
    path.chmod(0o644)
    with pytest.raises(ValueError, match="store_file_invalid"):
        StoreDB(path)
    with pytest.raises(ValueError, match="absolute"):
        StoreDB("store.db")


def test_sync_command_arguments():
    args = parser().parse_args(["sync", "--shops-file", "/data/shops.json", "--store-file", "/data/store.db"])
    assert (args.command, str(args.shops_file), str(args.store_file), args.timeout) == (
        "sync", "/data/shops.json", "/data/store.db", 30.0)
    with pytest.raises(SystemExit):
        parser().parse_args(["sync", "--shops-file", "/data/shops.json"])
    serve = parser().parse_args(["serve", "--shops-file", "/data/shops.json", "--auth-file", "/data/auth.db",
                                 "--public-url", PUBLIC])
    assert serve.store_file is None


# ------------------------------------------------------------------------- ads

def ads_row(day, expense, gmv, **extra):
    return {"date": day, "impression": 1000, "clicks": 50, "expense": expense, "direct_order": 1, "direct_item_sold": 1,
            "direct_gmv": gmv / 2, "broad_order": 2, "broad_item_sold": 2, "broad_gmv": gmv, "ctr": 0.05, **extra}


async def test_ads_load_90_days_then_the_last_7_days_every_six_hours(base, clock):
    shopee = Shopee()
    shopee.ads["111"] = [ads_row("18-10-2026", 10000.4, 80000), ads_row("19-10-2026", 20000, 100000.0)]
    async with running(base, clock, shopee) as app:
        assert await app.sync(NOW) == 0
        sent = [(params["start_date"], params["end_date"]) for params in shopee.sent("get_all_cpc_ads_daily_performance")]
        assert sent[0][0] == "22-07-2026" and sent[-1][1] == "19-10-2026"          # 90 days up to yesterday
        assert app.db.ads_daily(*RANGE) == [
            {"shop_id": "111", "date": "2026-10-18", "expense": 10000, "impressions": 1000, "clicks": 50,
             "orders": 2, "gmv": 80000, "direct_orders": 1, "direct_gmv": 40000},
            {"shop_id": "111", "date": "2026-10-19", "expense": 20000, "impressions": 1000, "clicks": 50,
             "orders": 2, "gmv": 100000, "direct_orders": 1, "direct_gmv": 50000}]

        shopee.requests.clear()
        await app.sync(NOW + 6 * 3600 - 1)
        assert shopee.sent("get_all_cpc_ads_daily_performance") == []

        shopee.ads["111"][1] = ads_row("19-10-2026", 25000, 100000)                  # Shopee corrected the day
        await app.sync(NOW + 6 * 3600)
        (params,) = shopee.sent("get_all_cpc_ads_daily_performance")
        assert (params["start_date"], params["end_date"]) == ("13-10-2026", "19-10-2026")
        assert app.db.ads_daily("2026-10-19", "2026-10-19")[0]["expense"] == 25000


async def test_a_metric_shopee_leaves_out_stays_null(base, clock):
    shopee = Shopee()
    row = ads_row("19-10-2026", 20000, 100000)
    del row["broad_gmv"]
    shopee.ads["111"] = [row]
    async with running(base, clock, shopee) as app:
        await app.sync(NOW)
        assert app.db.ads_daily(*RANGE)[0]["gmv"] is None


async def test_ads_and_orders_fail_apart(base, clock):
    shopee = Shopee()
    shopee.orders["111"] = [order("A", wib(1), "COMPLETED", KAOS, pay_time=wib(1))]
    shopee.fail = lambda shop_id, api, params: (
        {"error": "error_permission", "message": "no ads permission", "request_id": "r"}
        if api == "get_all_cpc_ads_daily_performance" else None)
    async with running(base, clock, shopee) as app:
        assert await app.sync(NOW) == 0
        assert app.db.orders_daily(*RANGE)[0]["orders_paid"] == 1
        assert app.db.ads_state("111")["synced_at"] is None
        assert "error_permission" in app.db.ads_state("111")["error"]

        # The next run tries the ads again (still the 90 days), and a working run clears the error.
        shopee.fail = lambda shop_id, api, params: None
        shopee.requests.clear()
        await app.sync(NOW + 60)
        assert shopee.sent("get_all_cpc_ads_daily_performance")[0]["start_date"] == "22-07-2026"
        assert app.db.ads_state("111") == {"synced_at": NOW + 60, "error": None}

        shopee.fail = lambda shop_id, api, params: (
            {"error": "error_server", "message": "", "request_id": "r"} if api == "get_order_list" else None)
        await app.sync(NOW + 6 * 3600 + 60)
        assert app.db.ads_state("111")["synced_at"] == NOW + 6 * 3600 + 60


def test_an_item_listed_twice_while_paging_is_kept_once(tmp_path):
    db = StoreDB(str(tmp_path / "store.db"))
    row = {"item_id": "1", "model_id": "", "sku": "KAOS", "name": "Kaos", "variant": "", "price": 1000,
           "stock": 5, "status": "NORMAL"}
    db.replace_products("111", [row, {**row, "stock": 4}], 100)
    assert [(r["item_id"], r["stock"]) for r in db.products("111")["rows"]] == [("1", 4)]
