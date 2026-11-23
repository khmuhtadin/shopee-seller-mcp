"""Offline tests for POST /api/dashboard/ads-write. Shopee is played by ``httpx.MockTransport``."""
import json

import httpx

from test_admin_shops import base, clock  # noqa: F401
from test_dashboard_api import AUTH
from test_store_sync import Shopee, running

ADS_WRITE = "/api/dashboard/ads-write"
PAUSE = {"reference_id": "r1", "campaign_id": "555", "edit_action": "pause"}


class AdsShopee(Shopee):
    """Answers edit_manual_product_ads from ``answer`` and records the JSON bodies."""

    def __init__(self):
        super().__init__()
        self.writes = []
        self.answer = {"error": "", "message": "", "request_id": "r", "response": {"campaign_id": 555}}

    def __call__(self, request):
        if not request.url.path.endswith("/edit_manual_product_ads"):
            return super().__call__(request)
        self.writes.append((request.url.params["shop_id"], json.loads(request.content)))
        return httpx.Response(200, json=self.answer)


async def post(app, body, headers=AUTH):
    return await app.client.post(ADS_WRITE, json=body, headers=headers)


async def test_an_allowed_ads_write_is_sent_and_answered(base, clock):
    shopee = AdsShopee()
    async with running(base, clock, shopee) as app:
        response = await post(app, {"shop_id": "111", "api": "v2.ads.edit_manual_product_ads", "request": PAUSE})
        assert response.status_code == 200, response.text
        assert response.json() == {"response": {"campaign_id": 555}}
        assert shopee.writes == [("111", {**PAUSE, "campaign_id": 555})]


async def test_other_apis_are_refused_and_send_nothing(base, clock):
    shopee = AdsShopee()
    async with running(base, clock, shopee) as app:
        for api in ("v2.product.update_stock", "v2.ads.get_total_balance", None):
            response = await post(app, {"shop_id": "111", "api": api, "request": PAUSE})
            assert response.status_code == 400, response.text
        assert shopee.writes == []


async def test_an_invalid_request_is_400(base, clock):
    shopee = AdsShopee()
    async with running(base, clock, shopee) as app:
        response = await post(app, {"shop_id": "111", "api": "v2.ads.edit_manual_product_ads", "request": {"edit_action": "pause"}})
        assert response.status_code == 400, response.text
        assert shopee.writes == []


async def test_a_shopee_error_is_502(base, clock):
    shopee = AdsShopee()
    shopee.answer = {"error": "ads.campaign_not_found", "message": "no such campaign", "request_id": "r", "response": {}}
    async with running(base, clock, shopee) as app:
        response = await post(app, {"shop_id": "111", "api": "v2.ads.edit_manual_product_ads", "request": PAUSE})
        assert response.status_code == 502
        assert "campaign_not_found" in response.json()["error"]


async def test_unknown_shops_are_404_and_the_token_is_required(base, clock):
    shopee = AdsShopee()
    async with running(base, clock, shopee) as app:
        response = await post(app, {"shop_id": "999", "api": "v2.ads.edit_manual_product_ads", "request": PAUSE})
        assert response.status_code == 404
        response = await post(app, {"shop_id": "111", "api": "v2.ads.edit_manual_product_ads", "request": PAUSE}, headers={})
        assert response.status_code == 401
        assert shopee.writes == []
