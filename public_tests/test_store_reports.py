"""Offline tests for the dashboard store reports (/api/dashboard/orders-daily, /returns-daily, /reasons,
/sku-sales, /products, /sync-status).

The store file is filled by a real poller run against the fake Shopee of ``test_store_sync``; the routes
must answer from the file alone.
"""
from test_admin_shops import base, clock  # noqa: F401
from test_dashboard_api import AUTH
from test_store_sync import MUG, NOW, ads_row, PRODUCT_ROWS, SHIRT, SHOPS, Shopee, line, order, returned, running, wib

ORDERS = "/api/dashboard/orders-daily"
RETURNS = "/api/dashboard/returns-daily"
REASONS = "/api/dashboard/reasons"
SKUS = "/api/dashboard/sku-sales"
PRODUCTS = "/api/dashboard/products"
STATUS = "/api/dashboard/sync-status"
ADS = "/api/dashboard/ads-daily"
RANGED = (ORDERS, RETURNS, REASONS, SKUS, ADS)
RANGE = {"from": "2026-10-01", "to": "2026-10-02"}


def filled():
    """store-a (111) and store-b (222) with the same day of business, and a sandbox shop that must never show."""
    shopee = Shopee()
    for shop_id in ("111", "222", "999"):
        shopee.orders[shop_id] = [
            order("A", wib(1), "COMPLETED", [line("Kaos", 2, 50000.0, model_sku="SKU-RED")], pay_time=wib(1)),
            order("B", wib(2), "CANCELLED", [line("Mug", 1, 30000, item_sku="MUG-1")], cancel_reason="Unpaid Order"),
            order("C", wib(3), "SHIPPED", [line("Mug", 1, 30000, item_sku="MUG-1")]),          # outside RANGE
        ]
        shopee.returns[shop_id] = [
            returned("R1", wib(2), 50000.0, "PHYSICAL_DMG",
                     [{"name": "Kaos", "item_sku": "KAOS", "variation_sku": "SKU-RED", "amount": 1}]),
            returned("R2", wib(2), 50000.0, "CHANGE_MIND",
                     [{"name": "Kaos", "item_sku": "KAOS", "variation_sku": "SKU-RED", "amount": 1}],
                     status="CANCELLED"),
        ]
        shopee.items[shop_id] = [MUG, SHIRT]
        shopee.ads[shop_id] = [ads_row("01-10-2026", 10000, 80000)]
    return shopee


async def test_reports_are_answered_from_the_store(base, clock):
    shopee = filled()
    async with running(base, clock, shopee, ("store-a", "store-b", "store-test")) as app:
        app.manager.invites.list_invites = lambda: [{"shops": ["store-a"], "names": {"store-a": "Toko A"}}]
        assert await app.sync(NOW) == 0
        shopee.requests.clear()
        both = (("111", "Toko A"), ("222", "store-b"))          # the shop name where known, else the alias

        response = await app.client.get(ORDERS, params=RANGE, headers=AUTH)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"rows": [
            {"shop_id": shop_id, "shop_name": name, "channel": "", "date": day, **counts}
            for shop_id, name in both for day, counts in (
                ("2026-10-01", {"orders_created": 1, "gmv_created": 100000, "orders_paid": 1, "gmv_paid": 100000,
                                "orders_cancelled": 0, "gmv_cancelled": 0, "orders_completed": 1,
                                "gmv_completed": 100000, "items_sold": 2}),
                ("2026-10-02", {"orders_created": 1, "gmv_created": 30000, "orders_paid": 0, "gmv_paid": 0,
                                "orders_cancelled": 1, "gmv_cancelled": 30000, "orders_completed": 0,
                                "gmv_completed": 0, "items_sold": 0}))]}

        assert (await app.client.get(RETURNS, params=RANGE, headers=AUTH)).json() == {"rows": [
            {"shop_id": shop_id, "shop_name": name, "date": "2026-10-02", "returns": 1, "refund_amount": 50000}
            for shop_id, name in both]}

        assert (await app.client.get(REASONS, params=RANGE, headers=AUTH)).json() == {"rows": [
            {"shop_id": shop_id, "shop_name": name, "kind": kind, "reason": reason, "count": 1}
            for shop_id, name in both for kind, reason in (("cancel", "Unpaid Order"), ("return", "PHYSICAL_DMG"))]}

        assert (await app.client.get(SKUS, params=RANGE, headers=AUTH)).json() == {"rows": [
            {"shop_id": shop_id, "shop_name": name, "sku": "SKU-RED", "product": "Kaos", "qty": 2, "gmv": 100000,
             "returned": 1} for shop_id, name in both]}

        assert (await app.client.get(PRODUCTS, params={"shop_id": "222"}, headers=AUTH)).json() == {
            "rows": PRODUCT_ROWS, "synced_at": NOW}

        assert (await app.client.get(STATUS, headers=AUTH)).json() == {"shops": [
            {"shop_id": shop_id, "shop_name": name, "synced_at": NOW, "error": None, "oldest_date": "2026-10-01"}
            for shop_id, name in both]}
        assert (await app.client.get(ADS, params=RANGE, headers=AUTH)).json() == {"rows": [
            {"shop_id": shop_id, "shop_name": name, "date": "2026-10-01", "expense": 10000, "impressions": 1000,
             "clicks": 50, "orders": 2, "gmv": 80000, "direct_orders": 1, "direct_gmv": 40000} for shop_id, name in both]}
        assert shopee.requests == []                            # no report calls Shopee


async def test_sync_status_before_the_first_poll_and_after_a_failure(base, clock):
    shopee = Shopee()
    shopee.fail = lambda shop_id, api, params: (
        {"error": "error_permission", "message": "no access", "request_id": "r"} if shop_id == "222" else None)
    async with running(base, clock, shopee, ("store-a", "store-b", "store-test")) as app:
        never = {"synced_at": None, "error": None, "oldest_date": None}
        assert (await app.client.get(STATUS, headers=AUTH)).json() == {"shops": [
            {"shop_id": "111", "shop_name": "store-a", **never}, {"shop_id": "222", "shop_name": "store-b", **never}]}
        assert await app.sync(NOW) == 1
        assert (await app.client.get(STATUS, headers=AUTH)).json() == {"shops": [
            {"shop_id": "111", "shop_name": "store-a", "synced_at": NOW, "error": None, "oldest_date": None},
            {"shop_id": "222", "shop_name": "store-b", "synced_at": None, "oldest_date": None,
             "error": "v2.order.get_order_list: error_permission: no access"}]}


async def test_a_shop_that_is_no_longer_connected_is_not_reported(base, clock):
    shopee = filled()
    async with running(base, clock, shopee, ("store-a", "store-b")) as app:
        await app.sync(NOW)
        app.manager.describe_detailed = lambda: [{"alias": "store-b", "env": "production", "shop_id": 222}]
        for path in RANGED:
            rows = (await app.client.get(path, params=RANGE, headers=AUTH)).json()["rows"]
            assert rows and {row["shop_id"] for row in rows} == {"222"}, path
        assert [row["shop_id"] for row in (await app.client.get(STATUS, headers=AUTH)).json()["shops"]] == ["222"]
        response = await app.client.get(PRODUCTS, params={"shop_id": "111"}, headers=AUTH)
        assert response.status_code == 400 and response.json() == {"error": "shop_id must be a connected live shop."}


async def test_routes_need_the_dashboard_token_a_valid_range_and_a_live_shop(base, clock):
    shopee = Shopee()
    async with running(base, clock, shopee, tuple(SHOPS)) as app:
        for path in (*RANGED, PRODUCTS, STATUS):
            response = await app.client.get(path, params={**RANGE, "shop_id": "111"})
            assert response.status_code == 401 and response.json() == {"error": "unauthorized"}
        # (ten failures per client are allowed before the throttle answers 429)
        assert (await app.client.get(STATUS, headers={"Authorization": "Bearer wrong"})).status_code == 401
        for path in RANGED:
            for params in ({}, {"from": "2026-10-01"}, {"from": "2026-10-02", "to": "2026-10-01"},
                           {"from": "1 Oct", "to": "2 Oct"}):
                response = await app.client.get(path, params=params, headers=AUTH)
                assert response.status_code == 400 and isinstance(response.json()["error"], str), params
            assert (await app.client.get(path, params=RANGE, headers=AUTH)).json() == {"rows": []}
        for params in ({}, {"shop_id": "999"}, {"shop_id": "12345"}):      # missing, sandbox, unknown
            assert (await app.client.get(PRODUCTS, params=params, headers=AUTH)).status_code == 400
        assert (await app.client.get(PRODUCTS, params={"shop_id": "111"}, headers=AUTH)).json() == {
            "rows": [], "synced_at": None}
        assert (await app.client.get("/api/dashboard/returns", params=RANGE, headers=AUTH)).status_code == 404
    assert shopee.requests == []


async def test_reports_answer_503_without_a_store_file(base, clock):
    async with running(base, clock, Shopee(), store=False) as app:
        for path in (*RANGED, PRODUCTS, STATUS):
            assert (await app.client.get(path, params=RANGE)).status_code == 401
            response = await app.client.get(path, params=RANGE, headers=AUTH)
            assert response.status_code == 503 and "--store-file" in response.json()["error"]
        assert (await app.client.get("/api/dashboard/shops", headers=AUTH)).status_code == 200
