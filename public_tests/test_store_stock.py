"""Offline tests for POST /api/dashboard/stock.

Shopee is played by ``httpx.MockTransport``: no write API is ever called on a real shop.
"""
import json

import httpx
import pytest

from test_admin_shops import base, clock  # noqa: F401
from test_dashboard_api import AUTH
from test_store_sync import NOW, Shopee, running
from test_store_reports import filled

STOCK = "/api/dashboard/stock"
PRODUCTS = "/api/dashboard/products"


class WritableShopee(Shopee):
    """Answers update_stock from ``answer(shop_id, body)`` and records the JSON bodies."""

    def __init__(self):
        super().__init__()
        self.writes = []
        self.answer = lambda shop_id, body: {"error": "", "message": "", "request_id": "r", "response": {
            "success_list": [{"model_id": entry["model_id"], "stock": entry["seller_stock"][0]["stock"]}
                             for entry in body["stock_list"]]}}

    def __call__(self, request):
        if not request.url.path.endswith("/update_stock"):
            return super().__call__(request)
        body = json.loads(request.content)
        self.writes.append((request.url.params["shop_id"], body))
        return httpx.Response(200, json=self.answer(request.url.params["shop_id"], body))


def stock_of(products):
    return {(row["item_id"], row["model_id"]): row["stock"] for row in products["rows"]}


async def post(app, body, headers=AUTH):
    return await app.client.post(STOCK, json=body, headers=headers)


async def test_stock_is_written_per_item_and_the_store_file_follows(base, clock):
    shopee = WritableShopee()
    shopee.items["111"] = filled().items["111"]
    async with running(base, clock, shopee, ("store-a",)) as app:
        await app.sync(NOW)
        assert stock_of(app.db.products("111")) == {("1001", ""): 12, ("1002", "501"): 3, ("1002", "502"): 0}
        response = await post(app, {"shop_id": "111", "updates": [
            {"item_id": "1001", "model_id": "0", "stock": 25},       # no variants: "0" ...
            {"item_id": "1002", "model_id": "501", "stock": 7},
            {"item_id": "1002", "model_id": "502", "stock": 0}]})
        assert response.status_code == 200, response.text
        assert response.json() == {"results": [
            {"item_id": "1001", "model_id": "0", "ok": True, "stock": 25},
            {"item_id": "1002", "model_id": "501", "ok": True, "stock": 7},
            {"item_id": "1002", "model_id": "502", "ok": True, "stock": 0}]}
        assert shopee.writes == [
            ("111", {"item_id": 1001, "stock_list": [{"model_id": 0, "seller_stock": [{"stock": 25}]}]}),
            ("111", {"item_id": 1002, "stock_list": [{"model_id": 501, "seller_stock": [{"stock": 7}]},
                                                     {"model_id": 502, "seller_stock": [{"stock": 0}]}]})]
        assert stock_of((await app.client.get(PRODUCTS, params={"shop_id": "111"}, headers=AUTH)).json()) == {
            ("1001", ""): 25, ("1002", "501"): 7, ("1002", "502"): 0}


async def test_an_empty_model_id_also_means_no_variants(base, clock):
    shopee = WritableShopee()
    shopee.items["111"] = filled().items["111"]
    async with running(base, clock, shopee, ("store-a",)) as app:
        await app.sync(NOW)
        response = await post(app, {"shop_id": "111", "updates": [{"item_id": "1001", "model_id": "", "stock": 5}]})
        assert response.json() == {"results": [{"item_id": "1001", "model_id": "", "ok": True, "stock": 5}]}
        assert shopee.writes[0][1]["stock_list"][0]["model_id"] == 0
        assert stock_of(app.db.products("111"))[("1001", "")] == 5


async def test_rejections_are_reported_per_model_and_leave_the_store_file_alone(base, clock):
    shopee = WritableShopee()
    shopee.items["111"] = filled().items["111"]
    async with running(base, clock, shopee, ("store-a",)) as app:
        await app.sync(NOW)
        shopee.answer = lambda shop_id, body: {"error": "", "message": "", "request_id": "r", "response": {
            "success_list": [{"model_id": 501, "stock": 7}],
            "failure_list": [{"model_id": 502, "failed_reason": "Stock exceeds the limit."}]}}
        response = await post(app, {"shop_id": "111", "updates": [
            {"item_id": "1002", "model_id": "501", "stock": 7}, {"item_id": "1002", "model_id": "502", "stock": 99999}]})
        assert response.json() == {"results": [
            {"item_id": "1002", "model_id": "501", "ok": True, "stock": 7},
            {"item_id": "1002", "model_id": "502", "ok": False, "error": "Stock exceeds the limit."}]}
        assert stock_of(app.db.products("111"))[("1002", "502")] == 0

        shopee.answer = lambda shop_id, body: {"error": "error_permission", "message": "no access", "request_id": "r"}
        response = await post(app, {"shop_id": "111", "updates": [{"item_id": "1001", "model_id": "0", "stock": 1}]})
        assert response.json() == {"results": [
            {"item_id": "1001", "model_id": "0", "ok": False, "error": "permission: error_permission: no access"}]}
        assert stock_of(app.db.products("111"))[("1001", "")] == 12


async def test_a_dropped_connection_is_reported_as_unknown(base, clock):
    shopee = WritableShopee()
    shopee.items["111"] = filled().items["111"]
    async with running(base, clock, shopee, ("store-a",)) as app:
        await app.sync(NOW)

        def dropped(shop_id, body):
            raise httpx.ConnectError("down")
        shopee.answer = dropped
        response = await post(app, {"shop_id": "111", "updates": [{"item_id": "1001", "model_id": "0", "stock": 1}]})
        (result,) = response.json()["results"]
        assert result["ok"] is False and result["error"].startswith("request_failed: outcome_unknown")
        assert stock_of(app.db.products("111"))[("1001", "")] == 12


@pytest.mark.parametrize("body", [
    [], {}, {"shop_id": 111, "updates": []}, {"shop_id": "111"}, {"shop_id": "111", "updates": []},
    {"shop_id": "111", "updates": [{"item_id": "1", "model_id": "0", "stock": 1}] * 2},
    {"shop_id": "111", "updates": [{"item_id": "1", "model_id": "0", "stock": 1}] * 0},
    {"shop_id": "111", "updates": [{"item_id": "1", "model_id": "0", "stock": -1}]},
    {"shop_id": "111", "updates": [{"item_id": "1", "model_id": "0", "stock": 1.5}]},
    {"shop_id": "111", "updates": [{"item_id": "1", "model_id": "0", "stock": "5"}]},
    {"shop_id": "111", "updates": [{"item_id": "1", "model_id": "0", "stock": True}]},
    {"shop_id": "111", "updates": [{"item_id": 1, "model_id": "0", "stock": 1}]},
    {"shop_id": "111", "updates": [{"item_id": "x", "model_id": "0", "stock": 1}]},
    {"shop_id": "111", "updates": [{"item_id": "1", "model_id": "a", "stock": 1}]},
    {"shop_id": "111", "updates": [{"item_id": str(n), "model_id": "0", "stock": 1} for n in range(51)]},
])
async def test_bad_bodies_are_400_and_send_nothing(base, clock, body):
    shopee = WritableShopee()
    async with running(base, clock, shopee, ("store-a",)) as app:
        response = await post(app, body)
        assert response.status_code == 400, response.text
        assert shopee.requests == [] and shopee.writes == []


async def test_unreadable_json_is_400(base, clock):
    async with running(base, clock, WritableShopee(), ("store-a",)) as app:
        response = await app.client.post(STOCK, content=b"{nope", headers=AUTH)
        assert response.status_code == 400


async def test_unknown_and_sandbox_shops_are_404_and_the_token_is_required(base, clock):
    shopee = WritableShopee()
    async with running(base, clock, shopee, ("store-a", "store-test")) as app:
        update = [{"item_id": "1001", "model_id": "0", "stock": 1}]
        assert (await post(app, {"shop_id": "555", "updates": update})).status_code == 404
        assert (await post(app, {"shop_id": "999", "updates": update})).status_code == 404
        assert (await post(app, {"shop_id": "111", "updates": update}, headers={})).status_code == 401
        assert shopee.requests == [] and shopee.writes == []
