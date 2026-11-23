"""Offline tests for GET /api/dashboard/live-stock. Shopee is played by ``httpx.MockTransport``; only reads happen."""
import pytest

from test_admin_shops import base, clock  # noqa: F401
from test_dashboard_api import AUTH
from test_store_item import ItemShopee, listing, model
from test_store_sync import running

LIVE = "/api/dashboard/live-stock"


def stored(item_id, model_id, stock):
    return {"item_id": item_id, "model_id": model_id, "sku": "", "name": "", "variant": "", "price": 1, "stock": stock,
            "status": "NORMAL"}


async def get(app, **params):
    return await app.client.get(LIVE, params=params, headers=AUTH)


async def test_live_stock_of_plain_and_variant_items_is_written_to_the_store(base, clock):
    shopee = ItemShopee()
    shopee.listed["1001"] = listing(1001)
    shopee.listed["1002"] = {key: value for key, value in listing(1002, has_model=True).items() if key != "stock_info_v2"}
    shopee.variants["1002"] = {"tier_variation": [], "model": [model(501, "A", [0], 1, 3471), model(502, "B", [1], 1, 0)]}
    async with running(base, clock, shopee) as app:
        app.db.replace_products("111", [stored("1001", "", 99), stored("1002", "501", 99), stored("1002", "502", 99)], 1)
        response = await get(app, shop_id="111", item_ids="1001,1002,1003")
        assert response.status_code == 200, response.text
        rows = response.json()["rows"]
        assert sorted(rows, key=lambda row: (row["item_id"], row["model_id"])) == [
            {"item_id": "1001", "model_id": "", "stock": 5},
            {"item_id": "1002", "model_id": "501", "stock": 3471},
            {"item_id": "1002", "model_id": "502", "stock": 0}]   # 1003 is unknown to Shopee: absent
        assert {(row["item_id"], row["model_id"]): row["stock"] for row in app.db.products("111")["rows"]} == {
            ("1001", ""): 5, ("1002", "501"): 3471, ("1002", "502"): 0}
        assert [api for _, api, _ in shopee.requests].count("get_item_base_info") == 1


async def test_unknown_shops_are_404(base, clock):
    async with running(base, clock, ItemShopee()) as app:
        assert (await get(app, shop_id="999", item_ids="1")).status_code == 404


@pytest.mark.parametrize("item_ids", ["", "x", "0", "1,,2", "1,x", ",".join(str(n) for n in range(1, 52))])
async def test_bad_item_ids_are_400_and_send_nothing(base, clock, item_ids):
    shopee = ItemShopee()
    async with running(base, clock, shopee) as app:
        assert (await get(app, shop_id="111", item_ids=item_ids)).status_code == 400
        assert shopee.requests == []


async def test_fifty_ids_are_allowed(base, clock):
    async with running(base, clock, ItemShopee()) as app:
        response = await get(app, shop_id="111", item_ids=",".join(str(n) for n in range(1, 51)))
        assert response.status_code == 200 and response.json() == {"rows": []}


async def test_a_shopee_error_is_502(base, clock):
    shopee = ItemShopee()
    shopee.fail = lambda shop_id, api, params: {"error": "error_auth", "message": "bad", "request_id": "r"}
    async with running(base, clock, shopee) as app:
        response = await get(app, shop_id="111", item_ids="1")
        assert response.status_code == 502 and "error_auth" in response.json()["error"]


async def test_the_dashboard_token_is_required(base, clock):
    async with running(base, clock, ItemShopee()) as app:
        assert (await app.client.get(LIVE, params={"shop_id": "111", "item_ids": "1"})).status_code == 401
