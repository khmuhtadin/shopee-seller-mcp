"""Offline tests for the dashboard reports (/api/dashboard/orders-daily, /returns, /products).

The aggregation is tested with an injected ``execute`` (no HTTP at all); the routes are
tested through the app with real ``Transport`` objects backed by ``httpx.MockTransport``.
"""
import contextlib
from datetime import date, datetime

import httpx
import pytest

from shopee_mcp.http_server import create_app
from shopee_mcp.multi_server import MultiShopMCPService
from shopee_mcp.multi_shop import MultiShopRegistry, load_shop_config
from shopee_mcp.policy import Policy
from shopee_mcp.results import ArtifactStore
from shopee_mcp.shop_admin import ShopManager
from shopee_mcp.store_reports import (ITEM_BASE_INFO_API, ITEM_LIST_API, MODEL_LIST_API, ORDER_DETAIL_API,
                                      ORDER_LIST_API, RETURN_LIST_API, WIB, ReportError, orders_daily, parse_range,
                                      products, returns, windows)
from shopee_mcp.transport import Transport
from test_admin_shops import PARTNERS, base, catalog, clock, write_shops  # noqa: F401
from test_credentials import make_env
from test_dashboard_api import AUTH, TOKEN
from test_http_server import PUBLIC, client_for, new_store
from test_multi_server import no_sleep

SHOP = {"shop_id": "111", "shop_name": "Toko A"}
OCT_1, OCT_2 = date(2026, 10, 1), date(2026, 10, 2)


def wib(day, hour=12, minute=0, second=0):
    return int(datetime(2026, 10, day, hour, minute, second, tzinfo=WIB).timestamp())


def ok(response):
    return {"error": "", "message": "", "request_id": "req", "response": response}


class Fake:
    """Injected ``execute``: records every call and answers from ``handler``."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def __call__(self, api_name, request):
        self.calls.append((api_name, dict(request)))
        return self.handler(api_name, request)

    def names(self):
        return [api_name for api_name, _ in self.calls]


def line(name, quantity, price, *, model_sku="", item_sku=""):
    return {"item_name": name, "item_sku": item_sku, "model_sku": model_sku, "model_quantity_purchased": quantity,
            "model_discounted_price": price, "model_original_price": price * 2}


def order(order_sn, created, status, items, *, pay_time=None, cancel_reason="", cod=False):
    return {"order_sn": order_sn, "create_time": created, "order_status": status, "cod": cod, "pay_time": pay_time,
            "cancel_reason": cancel_reason, "item_list": items}


def order_shop(orders):
    """Fake shop: one list page per call window, details looked up by order_sn."""
    by_sn = {entry["order_sn"]: entry for entry in orders}

    def handler(api_name, request):
        if api_name == ORDER_LIST_API:
            listed = [{"order_sn": entry["order_sn"]} for entry in orders
                      if request["time_from"] <= entry["create_time"] <= request["time_to"]]
            return ok({"more": False, "next_cursor": "", "order_list": listed})
        assert api_name == ORDER_DETAIL_API
        return ok({"order_list": [by_sn[order_sn] for order_sn in request["order_sn_list"].split(",")]})
    return Fake(handler)


# ----------------------------------------------------------------- date ranges

def test_parse_range():
    assert parse_range("2026-10-01", "2026-10-01") == (OCT_1, OCT_1)
    assert parse_range("2026-01-01", "2026-04-02") == (date(2026, 1, 1), date(2026, 4, 2))   # 92 days
    for start, end in ((None, None), ("2026-10-01", None), ("01-10-2026", "2026-10-02"), ("2026-10-02", "2026-10-01"),
                       ("2026-01-01", "2026-04-03")):
        with pytest.raises(ReportError):
            parse_range(start, end)


def test_windows_are_wib_days_in_steps_of_at_most_15_days():
    assert windows(OCT_1, OCT_1) == [(wib(1, 0), wib(1, 23, 59, 59))]
    assert wib(1, 0) == int(datetime.fromisoformat("2026-09-30T17:00:00+00:00").timestamp())
    assert windows(OCT_1, date(2026, 10, 15)) == [(wib(1, 0), wib(15, 23, 59, 59))]
    assert windows(OCT_1, date(2026, 10, 31)) == [(wib(1, 0), wib(15, 23, 59, 59)), (wib(16, 0), wib(30, 23, 59, 59)),
                                                  (wib(31, 0), wib(31, 23, 59, 59))]
    spans = windows(date(2026, 1, 1), date(2026, 4, 2))
    assert len(spans) == 7 and all(1 <= end - start <= 15 * 86400 for start, end in spans)
    assert all(later[0] == earlier[1] + 1 for earlier, later in zip(spans, spans[1:]))


# ---------------------------------------------------------------------- orders

async def test_orders_are_bucketed_by_wib_creation_day():
    red = [line("Kaos", 1, 50000, model_sku="SKU-RED")]
    fake = order_shop([
        order("A", wib(1, 23, 59, 59), "READY_TO_SHIP", red, pay_time=wib(2, 0, 5)),   # paid the next day
        order("B", wib(2, 0, 0, 0), "READY_TO_SHIP", red, pay_time=wib(2, 0, 1)),      # 1 Oct 17:00 UTC
    ])
    result = await orders_daily(fake, SHOP, OCT_1, OCT_2)
    assert [(row["date"], row["orders_created"], row["orders_paid"]) for row in result["rows"]] == [
        ("2026-10-01", 1, 1), ("2026-10-02", 1, 1)]
    assert [(row["date"], row["qty"]) for row in result["skus"]] == [("2026-10-01", 1), ("2026-10-02", 1)]


async def test_order_counts_skus_and_cancel_reasons():
    red = line("Kaos", 2, 50000, model_sku="SKU-RED", item_sku="KAOS")
    mug = line("Mug", 1, 30000, item_sku="MUG-1")            # no variants: Shopee leaves model_sku empty
    fake = order_shop([
        order("UNPAID", wib(1), "UNPAID", [mug]),
        order("PAID", wib(1), "READY_TO_SHIP", [red], pay_time=wib(1)),
        order("COD", wib(1), "SHIPPED", [mug], cod=True),                                   # no pay_time yet
        order("DONE", wib(1), "COMPLETED", [red, line("Mug", 3, 30000, item_sku="MUG-1")], pay_time=wib(1)),
        order("PAID-CANCELLED", wib(1), "CANCELLED", [red], pay_time=wib(1), cancel_reason="Out of Stock"),
        order("NEVER-PAID", wib(1), "CANCELLED", [mug], cancel_reason="Unpaid Order"),
        order("NEVER-PAID-2", wib(1), "CANCELLED", [mug], cancel_reason="Unpaid Order"),
    ])
    result = await orders_daily(fake, SHOP, OCT_1, OCT_1)
    assert result["rows"] == [{
        "shop_id": "111", "shop_name": "Toko A", "date": "2026-10-01", "channel": "",
        "orders_created": 7, "gmv_created": 30000 + 100000 + 30000 + 190000 + 100000 + 30000 + 30000,
        "orders_paid": 4, "gmv_paid": 100000 + 30000 + 190000 + 100000,
        "orders_cancelled": 3, "gmv_cancelled": 100000 + 30000 + 30000,
        "orders_completed": 1, "gmv_completed": 190000,
        "items_sold": 2 + 1 + (2 + 3) + 2,
    }]
    assert result["skus"] == [
        {"shop_id": "111", "shop_name": "Toko A", "date": "2026-10-01", "sku": "MUG-1", "product": "Mug",
         "qty": 4, "gmv": 120000},
        {"shop_id": "111", "shop_name": "Toko A", "date": "2026-10-01", "sku": "SKU-RED", "product": "Kaos",
         "qty": 6, "gmv": 300000},
    ]
    assert sum(row["gmv"] for row in result["skus"]) == result["rows"][0]["gmv_paid"]
    assert result["cancel_reasons"] == [
        {"shop_id": "111", "shop_name": "Toko A", "date": "2026-10-01", "reason": "Out of Stock", "orders": 1},
        {"shop_id": "111", "shop_name": "Toko A", "date": "2026-10-01", "reason": "Unpaid Order", "orders": 2},
    ]
    assert all(request.get("response_optional_fields") == "item_list,pay_time,cancel_reason"
               for api_name, request in fake.calls if api_name == ORDER_DETAIL_API)


async def test_order_pagination_detail_batches_and_15_day_windows():
    first_window = [f"SN{number:03d}" for number in range(120)]

    def handler(api_name, request):
        if api_name == ORDER_LIST_API:
            if request["time_from"] != wib(1, 0):
                return ok({"more": False, "next_cursor": ""})      # an empty window has no order_list
            if "cursor" not in request:
                return ok({"more": True, "next_cursor": "100", "order_list": [{"order_sn": sn} for sn in first_window[:100]]})
            assert request["cursor"] == "100"
            return ok({"more": False, "next_cursor": "", "order_list": [{"order_sn": sn} for sn in first_window[100:]]})
        return ok({"order_list": [order(sn, wib(3), "COMPLETED", [line("Kaos", 1, 1000, model_sku="S")], pay_time=wib(3))
                                  for sn in request["order_sn_list"].split(",")]})
    fake = Fake(handler)
    result = await orders_daily(fake, SHOP, OCT_1, date(2026, 10, 20))
    assert fake.names() == [ORDER_LIST_API, ORDER_DETAIL_API, ORDER_DETAIL_API, ORDER_LIST_API, ORDER_DETAIL_API,
                            ORDER_LIST_API]
    lists = [request for api_name, request in fake.calls if api_name == ORDER_LIST_API]
    assert lists[0] == {"time_range_field": "create_time", "time_from": wib(1, 0), "time_to": wib(15, 23, 59, 59),
                        "page_size": 100}
    assert lists[1] == {**lists[0], "cursor": "100"}
    assert lists[2] == {"time_range_field": "create_time", "time_from": wib(16, 0), "time_to": wib(20, 23, 59, 59),
                        "page_size": 100}
    batches = [request["order_sn_list"].split(",") for api_name, request in fake.calls if api_name == ORDER_DETAIL_API]
    assert [len(batch) for batch in batches] == [50, 50, 20]
    assert [sn for batch in batches for sn in batch] == first_window
    assert len(result["rows"]) == 1 and result["rows"][0]["orders_created"] == 120
    assert result["rows"][0]["gmv_completed"] == 120000


async def test_shopee_error_stops_the_shop_report():
    fake = Fake(lambda api_name, request: {"error": "error_permission", "message": "no access", "request_id": "r"})
    with pytest.raises(ReportError, match="v2.order.get_order_list: error_permission: no access"):
        await orders_daily(fake, SHOP, OCT_1, OCT_1)
    assert len(fake.calls) == 1


# --------------------------------------------------------------------- returns

def returned(return_sn, created, refund, reason, items, status="ACCEPTED"):
    return {"return_sn": return_sn, "create_time": created, "refund_amount": refund, "reason": reason,
            "status": status, "item": items}


async def test_returns_rows_skus_reasons_and_pages():
    red = {"name": "Kaos", "item_sku": "KAOS", "variation_sku": "SKU-RED", "amount": 2}
    mug = {"name": "Mug", "item_sku": "MUG-1", "variation_sku": "", "amount": 1}
    pages = {
        "0": ok({"more": True, "return": [returned("R0", wib(1), 50000, "CHANGE_MIND", [red], status="CANCELLED"),
                                          returned("R1", wib(1, 23, 59, 59), 100000.0, "PHYSICAL_DMG", [red]),
                                          returned("R2", wib(2, 0, 0, 0), 30000, "NOT_RECEIPT", [mug])]}),
        # R2 again: a repeated entry is counted once.
        "1": ok({"more": False, "return": [returned("R2", wib(2, 0, 0, 0), 30000, "NOT_RECEIPT", [mug]),
                                           returned("R3", wib(2), 80000, "PHYSICAL_DMG", [red, mug])]}),
    }
    fake = Fake(lambda api_name, request: pages[request["page_no"]])
    result = await returns(fake, SHOP, OCT_1, OCT_2)
    assert fake.calls == [(RETURN_LIST_API, {"page_no": page_no, "page_size": "100", "create_time_from": wib(1, 0),
                                             "create_time_to": wib(2, 23, 59, 59)}) for page_no in ("0", "1")]
    assert result["rows"] == [
        {"shop_id": "111", "shop_name": "Toko A", "date": "2026-10-01", "returns": 1, "refund_amount": 100000},
        {"shop_id": "111", "shop_name": "Toko A", "date": "2026-10-02", "returns": 2, "refund_amount": 110000},
    ]
    assert [(row["date"], row["sku"], row["product"], row["qty"]) for row in result["skus"]] == [
        ("2026-10-01", "SKU-RED", "Kaos", 2), ("2026-10-02", "MUG-1", "Mug", 2), ("2026-10-02", "SKU-RED", "Kaos", 2)]
    assert [(row["date"], row["reason"], row["returns"]) for row in result["reasons"]] == [
        ("2026-10-01", "PHYSICAL_DMG", 1), ("2026-10-02", "NOT_RECEIPT", 1), ("2026-10-02", "PHYSICAL_DMG", 1)]


async def test_returns_use_15_day_windows():
    fake = Fake(lambda api_name, request: ok({"more": False}))
    assert await returns(fake, SHOP, OCT_1, date(2026, 10, 16)) == {"rows": [], "skus": [], "reasons": []}
    assert [(request["create_time_from"], request["create_time_to"], request["page_no"]) for _, request in fake.calls] == [
        (wib(1, 0), wib(15, 23, 59, 59), "0"), (wib(16, 0), wib(16, 23, 59, 59), "0")]


# -------------------------------------------------------------------- products

def priced(price, stock):
    return {"price_info": [{"current_price": price, "original_price": price * 2}],
            "stock_info_v2": {"summary_info": {"total_available_stock": stock, "total_reserved_stock": 1}}}


def product_handler(api_name, request):
    if api_name == ITEM_LIST_API:
        return ok({"item": [{"item_id": 1001, "item_status": "NORMAL"}, {"item_id": 1002, "item_status": "UNLIST"}],
                   "total_count": 2, "has_next_page": False})
    if api_name == ITEM_BASE_INFO_API:
        return ok({"item_list": [
            {"item_id": 1001, "item_name": "Mug", "item_sku": "MUG-1", "item_status": "NORMAL", "has_model": False,
             **priced(30000, 12)},
            # With variants the item carries no price_info; prices and stock come from get_model_list.
            {"item_id": 1002, "item_name": "Kaos", "item_sku": "KAOS", "item_status": "UNLIST", "has_model": True},
        ]})
    assert api_name == MODEL_LIST_API and request == {"item_id": "1002"}
    return ok({"tier_variation": [{"name": "Warna", "option_list": [{"option": "Merah"}, {"option": "Biru"}]},
                                  {"name": "Ukuran", "option_list": [{"option": "M"}, {"option": "L"}]}],
               "model": [{"model_id": 501, "model_sku": "SKU-RED-L", "tier_index": [0, 1], **priced(50000, 3)},
                         {"model_id": 502, "model_sku": "", "tier_index": [1, 0], **priced(55000, 0)}]})


PRODUCT_ROWS = [
    {"shop_id": "111", "shop_name": "Toko A", "item_id": "1001", "model_id": "", "sku": "MUG-1", "name": "Mug",
     "variant": "", "price": 30000, "stock": 12, "status": "NORMAL"},
    {"shop_id": "111", "shop_name": "Toko A", "item_id": "1002", "model_id": "501", "sku": "SKU-RED-L", "name": "Kaos",
     "variant": "Merah, L", "price": 50000, "stock": 3, "status": "UNLIST"},
    {"shop_id": "111", "shop_name": "Toko A", "item_id": "1002", "model_id": "502", "sku": "KAOS", "name": "Kaos",
     "variant": "Biru, M", "price": 55000, "stock": 0, "status": "UNLIST"},
]


async def test_products_one_row_per_variant():
    fake = Fake(product_handler)
    assert await products(fake, SHOP) == {"rows": PRODUCT_ROWS}
    assert fake.calls == [
        (ITEM_LIST_API, {"offset": 0, "page_size": 100, "item_status": ["NORMAL", "UNLIST", "BANNED", "REVIEWING"]}),
        (ITEM_BASE_INFO_API, {"item_id_list": ["1001", "1002"]}),
        (MODEL_LIST_API, {"item_id": "1002"}),
    ]


async def test_products_pagination_and_batches_of_50():
    def handler(api_name, request):
        if api_name == ITEM_LIST_API:
            start = request["offset"]
            if start == 200:
                return ok({"total_count": 120, "has_next_page": False})     # Shopee omits an empty item array
            count = 100 if start == 0 else 20
            return ok({"item": [{"item_id": 1 + start + index} for index in range(count)],
                       "has_next_page": True, "next_offset": start + 100})
        return ok({"item_list": [{"item_id": int(item_id), "item_name": "Mug", "item_sku": "", "item_status": "NORMAL",
                                  "has_model": False, **priced(1000, 1)} for item_id in request["item_id_list"]]})
    fake = Fake(handler)
    result = await products(fake, SHOP)
    assert [row["item_id"] for row in result["rows"]] == [str(number) for number in range(1, 121)]
    assert {row["sku"] for row in result["rows"]} == {""}
    assert [request["offset"] for api_name, request in fake.calls if api_name == ITEM_LIST_API] == [0, 100, 200]
    assert [len(request["item_id_list"]) for api_name, request in fake.calls
            if api_name == ITEM_BASE_INFO_API] == [50, 50, 20]


# ---------------------------------------------------------------------- routes

ORDERS = "/api/dashboard/orders-daily"
RETURNS = "/api/dashboard/returns"
PRODUCTS = "/api/dashboard/products"
RANGE = {"from": "2026-10-01", "to": "2026-10-02"}
# alias: (shop id, environment). Only production ("live") shops are reported.
SHOPS = {"store-a": (111, "production"), "store-b": (222, "production"), "store-c": (333, "production"),
         "store-test": (999, "sandbox")}
BASE_URLS = {"production": "https://partner.shopeemobile.com",
             "sandbox": "https://openplatform.sandbox.test-stable.shopee.sg"}


class FakeShopee:
    """httpx.MockTransport handler: ``answer(shop_id, path, params)`` returns a payload or an httpx.Response."""

    def __init__(self, answer):
        self.answer = answer
        self.requests = []

    def __call__(self, request):
        shop_id = request.url.params["shop_id"]
        self.requests.append((shop_id, request.url.path, request.url.params))
        payload = self.answer(shop_id, request.url.path, request.url.params)
        return payload if isinstance(payload, httpx.Response) else httpx.Response(200, json=payload)

    def paths(self, shop_id):
        return [path.rsplit("/", 1)[1] for shop, path, _ in self.requests if shop == shop_id]


@contextlib.asynccontextmanager
async def dashboard(base, clock, fake, aliases=tuple(SHOPS)):
    envs = {}
    for alias in aliases:
        shop_id, env = SHOPS[alias]
        envs[alias] = base / f"{alias}.env"
        make_env(envs[alias], SHOPEE_ENV=env, SHOPEE_BASE_URL=BASE_URLS[env], SHOPEE_SHOP_ID=str(shop_id),
                 SHOPEE_ACCESS_TOKEN_EXPIRES_AT="4102444800", SHOPEE_REFRESH_TOKEN_EXPIRES_AT="4102444800",
                 SHOPEE_AUTH_EXPIRES_AT="4102444800")
    shops_file = write_shops(base, envs)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        registry = MultiShopRegistry(load_shop_config(shops_file), transport_factory=lambda store, **_: Transport(
            store, client=http, sleep=no_sleep))
        service = MultiShopMCPService(catalog(), Policy("multi"), registry, ArtifactStore(base / "artifacts"))
        manager = ShopManager(shops_file, base, PUBLIC, PARTNERS, clock=clock)
        app = create_app(service, new_store(base, clock), PUBLIC, clock=clock, shop_manager=manager,
                         registry=registry, dashboard_token=TOKEN)
        async with app.run():
            async with client_for(app, "203.0.113.7") as client:
                yield client, manager


def order_answers(shop_id, path, params):
    if shop_id == "222":
        return {"error": "error_permission", "message": "no access", "request_id": "r"}
    if shop_id == "333":
        return httpx.Response(500, text="oops")
    if path.endswith("/get_order_list"):
        return ok({"more": False, "next_cursor": "", "order_list": [{"order_sn": "A"}, {"order_sn": "B"}]})
    assert params["order_sn_list"] == "A,B" and params["response_optional_fields"] == "item_list,pay_time,cancel_reason"
    kaos = [line("Kaos", 2, 50000.0, model_sku="SKU-RED")]
    return ok({"order_list": [order("A", wib(1), "COMPLETED", kaos, pay_time=wib(1)),
                              order("B", wib(2), "CANCELLED", kaos, cancel_reason="Unpaid Order")]})


async def test_orders_route_reports_live_shops_and_isolates_failures(base, clock):
    fake = FakeShopee(order_answers)
    async with dashboard(base, clock, fake) as (client, manager):
        manager.invites.list_invites = lambda: [{"shops": ["store-a"], "names": {"store-a": "Toko A"}}]
        response = await client.get(ORDERS, params=RANGE, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    shop = {"shop_id": "111", "shop_name": "Toko A", "channel": ""}
    assert data["rows"] == [
        {**shop, "date": "2026-10-01", "orders_created": 1, "gmv_created": 100000, "orders_paid": 1,
         "gmv_paid": 100000, "orders_cancelled": 0, "gmv_cancelled": 0, "orders_completed": 1,
         "gmv_completed": 100000, "items_sold": 2},
        {**shop, "date": "2026-10-02", "orders_created": 1, "gmv_created": 100000, "orders_paid": 0, "gmv_paid": 0,
         "orders_cancelled": 1, "gmv_cancelled": 100000, "orders_completed": 0, "gmv_completed": 0, "items_sold": 0},
    ]
    assert data["skus"] == [{"shop_id": "111", "shop_name": "Toko A", "date": "2026-10-01", "sku": "SKU-RED",
                             "product": "Kaos", "qty": 2, "gmv": 100000}]
    assert data["cancel_reasons"] == [{"shop_id": "111", "shop_name": "Toko A", "date": "2026-10-02",
                                       "reason": "Unpaid Order", "orders": 1}]
    assert data["errors"] == [
        {"shop_id": "222", "error": "v2.order.get_order_list: error_permission: no access"},
        {"shop_id": "333", "error": "http_error"},
    ]
    assert {shop_id for shop_id, _, _ in fake.requests} == {"111", "222", "333"}     # never the sandbox shop
    assert fake.paths("111") == ["get_order_list", "get_order_detail"]
    listed = fake.requests[0][2]
    assert (listed["time_range_field"], listed["time_from"], listed["time_to"], listed["page_size"]) == (
        "create_time", str(wib(1, 0)), str(wib(2, 23, 59, 59)), "100")
    assert "access-secret" not in response.text and "partner-secret" not in response.text


async def test_unexpected_response_shape_fails_only_that_shop(base, clock):
    def answer(shop_id, path, params):
        if path.endswith("/get_order_list"):
            return ok({"more": False, "next_cursor": "", "order_list": [{"order_sn": "A"}]})
        items = [line("Kaos", 1, 1000, model_sku="S")]
        entry = order("A", wib(1), "COMPLETED", items, pay_time=wib(1))
        if shop_id == "222":
            del entry["item_list"]
        return ok({"order_list": [entry]})
    async with dashboard(base, clock, FakeShopee(answer), ("store-a", "store-b")) as (client, _):
        data = (await client.get(ORDERS, params=RANGE, headers=AUTH)).json()
    assert [(row["shop_id"], row["shop_name"], row["orders_paid"]) for row in data["rows"]] == [("111", "store-a", 1)]
    assert data["errors"] == [{"shop_id": "222", "error": "request_failed: KeyError"}]


async def test_returns_route(base, clock):
    def answer(shop_id, path, params):
        assert path.endswith("/returns/get_return_list")
        assert (params["page_no"], params["page_size"]) == ("0", "100")
        assert (params["create_time_from"], params["create_time_to"]) == (str(wib(1, 0)), str(wib(2, 23, 59, 59)))
        item = {"name": "Kaos", "item_sku": "KAOS", "variation_sku": "SKU-RED", "amount": 1}
        return ok({"more": False, "return": [returned(f"R{shop_id}", wib(2), 50000.0, "PHYSICAL_DMG", [item])]})
    async with dashboard(base, clock, FakeShopee(answer), ("store-a", "store-b", "store-test")) as (client, _):
        response = await client.get(RETURNS, params=RANGE, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "rows": [{"shop_id": shop_id, "shop_name": alias, "date": "2026-10-02", "returns": 1, "refund_amount": 50000}
                 for shop_id, alias in (("111", "store-a"), ("222", "store-b"))],
        "skus": [{"shop_id": shop_id, "shop_name": alias, "date": "2026-10-02", "sku": "SKU-RED", "product": "Kaos",
                  "qty": 1} for shop_id, alias in (("111", "store-a"), ("222", "store-b"))],
        "reasons": [{"shop_id": shop_id, "shop_name": alias, "date": "2026-10-02", "reason": "PHYSICAL_DMG",
                     "returns": 1} for shop_id, alias in (("111", "store-a"), ("222", "store-b"))],
    }


async def test_products_route(base, clock):
    api_names = {"get_item_list": ITEM_LIST_API, "get_item_base_info": ITEM_BASE_INFO_API,
                 "get_model_list": MODEL_LIST_API}

    def answer(shop_id, path, params):
        if path.endswith("/get_item_list"):
            assert params.get_list("item_status") == ["NORMAL", "UNLIST", "BANNED", "REVIEWING"]
            assert (params["offset"], params["page_size"]) == ("0", "100")
            return product_handler(ITEM_LIST_API, {})
        if path.endswith("/get_item_base_info"):
            assert params["item_id_list"] == "1001,1002"
        return product_handler(api_names[path.rsplit("/", 1)[1]], {"item_id": params.get("item_id")})
    fake = FakeShopee(answer)
    async with dashboard(base, clock, fake, ("store-a", "store-test")) as (client, _):
        response = await client.get(PRODUCTS, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.json() == {"rows": [{**row, "shop_name": "store-a"} for row in PRODUCT_ROWS]}
    assert fake.paths("111") == ["get_item_list", "get_item_base_info", "get_model_list"]


async def test_routes_need_the_dashboard_token_and_a_valid_range(base, clock):
    fake = FakeShopee(lambda *_: pytest.fail("Shopee must not be called"))
    async with dashboard(base, clock, fake, ("store-a",)) as (client, _):
        for path in (ORDERS, RETURNS, PRODUCTS):
            response = await client.get(path, params=RANGE)
            assert response.status_code == 401 and response.json() == {"error": "unauthorized"}
        for path in (ORDERS, RETURNS):
            for params in ({}, {"from": "2026-10-01"}, {"from": "2026-10-02", "to": "2026-10-01"},
                           {"from": "2026-01-01", "to": "2026-04-03"}, {"from": "1 Oct", "to": "2 Oct"}):
                response = await client.get(path, params=params, headers=AUTH)
                assert response.status_code == 400 and isinstance(response.json()["error"], str), params
    assert fake.requests == []


async def test_only_sandbox_shops_gives_empty_reports(base, clock):
    fake = FakeShopee(lambda *_: pytest.fail("Shopee must not be called"))
    async with dashboard(base, clock, fake, ("store-test",)) as (client, _):
        assert (await client.get(ORDERS, params=RANGE, headers=AUTH)).json() == {
            "rows": [], "skus": [], "cancel_reasons": []}
        assert (await client.get(RETURNS, params=RANGE, headers=AUTH)).json() == {
            "rows": [], "skus": [], "reasons": []}
        assert (await client.get(PRODUCTS, headers=AUTH)).json() == {"rows": []}
    assert fake.requests == []
