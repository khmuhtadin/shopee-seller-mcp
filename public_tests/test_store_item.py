"""Offline tests for GET /api/dashboard/item. Shopee is played by ``httpx.MockTransport``; only reads happen."""
import pytest

from test_admin_shops import base, clock  # noqa: F401
from test_dashboard_api import AUTH
from test_store_sync import Shopee, running

ITEM = "/api/dashboard/item"
CDN = "https://cf.shopee.co.id/file/"


def listing(item_id, **extra):
    return {"item_id": item_id, "category_id": 102034, "item_name": "Lamp", "description": "Plain text.",
            "description_type": "normal", "item_sku": "LAMP", "weight": "0.1", "condition": "NEW", "has_model": False,
            "image": {"image_id_list": ["a", "b"], "image_url_list": [CDN + "a", CDN + "b"]},
            "dimension": {"package_length": 25, "package_width": 10, "package_height": 5},
            "brand": {"brand_id": 7, "original_brand_name": "Biutte.Co"},
            "price_info": [{"current_price": 80900}],
            "stock_info_v2": {"summary_info": {"total_available_stock": 5, "total_reserved_stock": 1}}, **extra}


def model(model_id, sku, tier_index, price, stock):
    return {"model_id": model_id, "model_sku": sku, "tier_index": tier_index, "price_info": [{"current_price": price}],
            "stock_info_v2": {"summary_info": {"total_available_stock": stock}}}


class ItemShopee(Shopee):
    """Answers get_item_base_info with whole items and get_model_list with the models and tiers of ``variants``."""

    def __init__(self):
        super().__init__()
        self.listed = {}     # item_id -> item as get_item_base_info returns it
        self.variants = {}   # item_id -> get_model_list response

    def get_item_base_info(self, shop_id, params):
        return {"item_list": [self.listed[item_id] for item_id in params["item_id_list"].split(",") if item_id in self.listed]}

    def get_model_list(self, shop_id, params):
        return self.variants[params["item_id"]]


async def get(app, **params):
    return await app.client.get(ITEM, params=params, headers=AUTH)


async def test_an_item_without_variants_has_one_model_with_an_empty_id(base, clock):
    shopee = ItemShopee()
    shopee.listed["1001"] = listing(1001)
    async with running(base, clock, shopee) as app:
        response = await get(app, shop_id="111", item_id="1001")
        assert response.status_code == 200, response.text
        assert response.json() == {
            "item_id": "1001", "name": "Lamp", "description": "Plain text.", "images": [CDN + "a", CDN + "b"],
            "weight_kg": 0.1, "dimension": {"length_cm": 25, "width_cm": 10, "height_cm": 5}, "brand": "Biutte.Co",
            "category_id": "102034", "condition": "NEW", "variations": [],
            "models": [{"model_id": "", "sku": "LAMP", "tier_index": [], "price": 80900, "stock": 5}]}
        assert [api for _, api, _ in shopee.requests] == ["get_item_base_info"]


async def test_variants_come_from_the_model_list_with_option_images(base, clock):
    shopee = ItemShopee()
    shopee.listed["1002"] = {key: value for key, value in listing(1002, has_model=True).items()
                             if key not in ("price_info", "stock_info_v2")}
    shopee.variants["1002"] = {
        "tier_variation": [{"name": "Warna", "option_list": [{"option": "Putih", "image": {"image_url": CDN + "w"}},
                                                             {"option": "Pink"}]}],
        "model": [model(501, "LAMP-W", [0], 30900, 3471), model(502, "", [1], 31900, 0)]}
    async with running(base, clock, shopee) as app:
        body = (await get(app, shop_id="111", item_id="1002")).json()
        assert body["variations"] == [{"name": "Warna", "options": [{"option": "Putih", "image": CDN + "w"},
                                                                    {"option": "Pink", "image": None}]}]
        assert body["models"] == [{"model_id": "501", "sku": "LAMP-W", "tier_index": [0], "price": 30900, "stock": 3471},
                                  {"model_id": "502", "sku": "LAMP", "tier_index": [1], "price": 31900, "stock": 0}]


async def test_extended_descriptions_are_joined_and_missing_measures_are_null(base, clock):
    shopee = ItemShopee()
    shopee.listed["1003"] = listing(1003, description="", description_type="extended", weight="0",
                                    dimension={"package_length": 0, "package_width": 0, "package_height": 0},
                                    brand={"brand_id": 0, "original_brand_name": "NoBrand"},
                                    description_info={"extended_description": {"field_list": [
                                        {"field_type": "text", "text": "First"},
                                        {"field_type": "image", "image_info": {"image_url": CDN + "x"}},
                                        {"field_type": "text", "text": "Second"}]}})
    async with running(base, clock, shopee) as app:
        body = (await get(app, shop_id="111", item_id="1003")).json()
        assert body["description"] == "First\nSecond"
        assert body["weight_kg"] is None and body["dimension"] is None and body["brand"] is None


async def test_unknown_items_and_shops_are_404(base, clock):
    async with running(base, clock, ItemShopee(), ("store-a", "store-test")) as app:
        assert (await get(app, shop_id="111", item_id="1")).status_code == 404
        assert (await get(app, shop_id="222", item_id="1")).status_code == 404
        assert (await get(app, shop_id="999", item_id="1")).status_code == 404   # sandbox shops are not reported


@pytest.mark.parametrize("params", [{"shop_id": "111"}, {"shop_id": "111", "item_id": "x"},
                                    {"shop_id": "111", "item_id": "0"}, {"shop_id": "111", "item_id": "1,2"}])
async def test_bad_item_ids_are_400_and_send_nothing(base, clock, params):
    shopee = ItemShopee()
    async with running(base, clock, shopee) as app:
        assert (await get(app, **params)).status_code == 400
        assert shopee.requests == []


async def test_a_shopee_error_is_502(base, clock):
    shopee = ItemShopee()
    shopee.fail = lambda shop_id, api, params: {"error": "error_auth", "message": "bad", "request_id": "r"}
    async with running(base, clock, shopee) as app:
        response = await get(app, shop_id="111", item_id="1")
        assert response.status_code == 502 and "error_auth" in response.json()["error"]


async def test_the_dashboard_token_is_required(base, clock):
    async with running(base, clock, ItemShopee()) as app:
        assert (await app.client.get(ITEM, params={"shop_id": "111", "item_id": "1"})).status_code == 401
