"""Offline tests for GET /api/dashboard/ads-balance. Shopee is played by ``httpx.MockTransport``; only reads happen."""
from test_admin_shops import base, clock  # noqa: F401
from test_dashboard_api import AUTH
from test_store_sync import Shopee, running

BALANCE = "/api/dashboard/ads-balance"


class BalanceShopee(Shopee):
    def get_total_balance(self, shop_id, params):
        return {"total_balance": {"111": 60123456.4, "222": 5}[shop_id], "data_timestamp": 1}


async def test_balances_are_rounded_and_one_failing_shop_goes_into_errors(base, clock):
    shopee = BalanceShopee()
    shopee.fail = lambda shop_id, api, params: (
        {"error": "error_auth", "message": "bad token", "request_id": "r"} if shop_id == "222" else None)
    async with running(base, clock, shopee, aliases=("store-a", "store-b", "store-test")) as app:
        response = await app.client.get(BALANCE, headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["rows"] == [{"shop_id": "111", "shop_name": "store-a", "balance": 60123456}]
        assert body["errors"] == [{"shop_id": "222", "shop_name": "store-b", "error": "error_auth: bad token"}]
        assert sorted(shop for shop, _, _ in shopee.requests) == ["111", "222"]   # the sandbox shop is not asked


async def test_the_dashboard_token_is_required(base, clock):
    async with running(base, clock, BalanceShopee()) as app:
        assert (await app.client.get(BALANCE)).status_code == 401
