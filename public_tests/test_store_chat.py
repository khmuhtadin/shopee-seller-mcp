"""Offline tests for /api/dashboard/chat/*. Shopee is played by ``httpx.MockTransport``."""
import json

from test_admin_shops import base, clock  # noqa: F401
from test_dashboard_api import AUTH
from test_store_sync import Shopee, running

CONVERSATIONS = "/api/dashboard/chat/conversations"
MESSAGES = "/api/dashboard/chat/messages"
SEND = "/api/dashboard/chat/send"
ORDER = "/api/dashboard/chat/order"
READ = "/api/dashboard/chat/read"


class ChatShopee(Shopee):
    def __init__(self):
        super().__init__()
        self.bodies = []   # JSON bodies of POST requests

    def __call__(self, request):
        if request.method == "POST":
            self.bodies.append(json.loads(request.content))
        return super().__call__(request)

    def get_conversation_list(self, shop_id, params):
        return {"page_result": {"page_size": 1, "more": True,
                                "next_cursor": {"next_message_time_nano": "1730000000000000000", "conversation_id": "9"}},
                "conversations": [{"conversation_id": "12345678901234567", "to_id": 777, "to_name": "budi",
                                   "latest_message_id": "2447710987178410353",
                                   "to_avatar": "", "shop_id": 111, "unread_count": 2, "pinned": False,
                                   "latest_message_type": "text", "latest_message_content": {"text": "halo"},
                                   "latest_message_from_id": 777, "last_message_timestamp": 1764200000123456789}]}

    def get_message(self, shop_id, params):
        if params["conversation_id"] == "999":   # a chat holding only an order card
            if "message_id_list" not in params:
                return {"page_result": {"next_offset": "0", "page_size": 0}, "messages": []}
            return {"page_result": {"next_offset": "0", "page_size": 1}, "messages": [
                {"message_id": "2447710987178410353", "from_id": 777, "to_id": 5, "from_shop_id": 0, "to_shop_id": 111,
                 "message_type": "order", "content": {"shop_id": 111, "order_sn": "251121ABC", "card_source": 1},
                 "conversation_id": "999", "created_timestamp": 1764200000}]}
        return {"page_result": {"next_offset": "2312493915016954227", "page_size": 2}, "messages": [
            {"message_id": "2", "from_id": 5, "to_id": 777, "from_shop_id": 111, "to_shop_id": 0, "message_type": "text",
             "content": {"text": "siap kak"}, "conversation_id": "12345678901234567", "created_timestamp": 1764200100},
            {"message_id": "1", "from_id": 777, "to_id": 5, "from_shop_id": 0, "to_shop_id": 111, "message_type": "image",
             "content": {"url": "https://cf.shopee.co.id/file/x"}, "conversation_id": "12345678901234567",
             "created_timestamp": 1764200000}]}

    def get_order_detail(self, shop_id, params):
        if params["order_sn_list"] != "251121ABC":
            return {"order_list": []}
        return {"order_list": [{"order_sn": "251121ABC", "order_status": "SHIPPED", "total_amount": 158000.0,
                                "create_time": 1764200000, "item_list": [
                                    {"item_name": "Lampu Meja", "model_name": "Putih", "model_quantity_purchased": 2,
                                     "model_discounted_price": 79000.0, "image_info": {"image_url": "https://cf.shopee.co.id/file/a"}}]}]}

    def read_conversation(self, shop_id, params):
        return {}

    def send_message(self, shop_id, params):
        return {"to_id": 777, "message_id": "3", "message_type": "text", "content": {"text": "ok"},
                "conversation_id": "12345678901234567", "created_timestamp": 1764200200}


async def test_conversations_newest_first_with_a_cursor(base, clock):
    shopee = ChatShopee()
    async with running(base, clock, shopee) as app:
        response = await app.client.get(CONVERSATIONS, params={"shop_id": "111", "unread": "1"}, headers=AUTH)
        assert response.status_code == 200, response.text
        assert response.json() == {"next_cursor": "1730000000000000000", "conversations": [{
            "conversation_id": "12345678901234567", "to_id": "777", "latest_message_id": "2447710987178410353",
            "to_name": "budi", "to_avatar": "",
            "unread_count": 2, "pinned": False, "last_message_type": "text", "last_message_text": "halo",
            "last_from_buyer": True, "last_message_at": 1764200000123}]}
        sent = shopee.sent("get_conversation_list")[0]
        assert (sent["direction"], sent["type"]) == ("older", "unread") and "next_timestamp_nano" not in sent
        await app.client.get(CONVERSATIONS, params={"shop_id": "111", "cursor": "1730000000000000000"}, headers=AUTH)
        sent = shopee.sent("get_conversation_list")[1]
        assert (sent["direction"], sent["type"], sent["next_timestamp_nano"]) == ("older", "all", "1730000000000000000")


async def test_messages_mark_our_own_and_show_images(base, clock):
    shopee = ChatShopee()
    async with running(base, clock, shopee) as app:
        response = await app.client.get(MESSAGES, params={"shop_id": "111", "conversation_id": "12345678901234567",
                                                          "latest_message_id": "2"},
                                        headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["next_offset"] == "2312493915016954227"
        assert [(m["from_shop"], m["text"], m["image_url"], m["created_at"]) for m in body["messages"]] == [
            (True, "siap kak", "", 1764200100000), (False, "", "https://cf.shopee.co.id/file/x", 1764200000000)]
        assert len(shopee.sent("get_message")) == 1   # not empty: no second request


async def test_a_chat_with_only_an_order_card_is_read_by_its_latest_message_id(base, clock):
    shopee = ChatShopee()
    async with running(base, clock, shopee) as app:
        response = await app.client.get(MESSAGES, params={"shop_id": "111", "conversation_id": "999",
                                                          "latest_message_id": "2447710987178410353"}, headers=AUTH)
        assert response.status_code == 200, response.text
        assert [(m["type"], m["order_sn"], m["from_shop"]) for m in response.json()["messages"]] == [("order", "251121ABC", False)]
        assert shopee.sent("get_message")[1]["message_id_list"] == "[2447710987178410353]"


async def test_send_posts_one_text_message(base, clock):
    shopee = ChatShopee()
    async with running(base, clock, shopee) as app:
        response = await app.client.post(SEND, json={"shop_id": "111", "to_id": "777", "text": "  ok  "}, headers=AUTH)
        assert response.status_code == 200, response.text
        assert response.json()["message"]["message_id"] == "3"
        assert shopee.bodies == [{"to_id": 777, "message_type": "text", "content": {"text": "ok"}}]


async def test_bad_input_and_unknown_shops_send_nothing(base, clock):
    shopee = ChatShopee()
    async with running(base, clock, shopee) as app:
        assert (await app.client.post(SEND, json={"shop_id": "111", "to_id": "777", "text": " "}, headers=AUTH)).status_code == 400
        assert (await app.client.post(SEND, json={"shop_id": "111", "to_id": "x", "text": "a"}, headers=AUTH)).status_code == 400
        assert (await app.client.post(SEND, json={"shop_id": "999", "to_id": "777", "text": "a"}, headers=AUTH)).status_code == 404
        assert (await app.client.get(MESSAGES, params={"shop_id": "111", "conversation_id": "x"}, headers=AUTH)).status_code == 400
        assert shopee.requests == []


async def test_a_shopee_error_is_502(base, clock):
    shopee = ChatShopee()
    shopee.fail = lambda shop_id, api, params: {"error": "error_permission", "message": "no", "request_id": "r"}
    async with running(base, clock, shopee) as app:
        response = await app.client.get(CONVERSATIONS, params={"shop_id": "111"}, headers=AUTH)
        assert response.status_code == 502 and "error_permission" in response.json()["error"]


async def test_the_dashboard_token_is_required(base, clock):
    async with running(base, clock, ChatShopee()) as app:
        assert (await app.client.get(CONVERSATIONS, params={"shop_id": "111"})).status_code == 401


async def test_an_order_card_shows_status_total_and_items(base, clock):
    shopee = ChatShopee()
    async with running(base, clock, shopee) as app:
        response = await app.client.get(ORDER, params={"shop_id": "111", "order_sn": "251121ABC"}, headers=AUTH)
        assert response.status_code == 200, response.text
        assert response.json() == {"order_sn": "251121ABC", "status": "SHIPPED", "total": 158000, "created_at": 1764200000000,
                                   "items": [{"name": "Lampu Meja", "variant": "Putih", "qty": 2, "price": 79000,
                                              "image_url": "https://cf.shopee.co.id/file/a"}]}
        assert shopee.sent("get_order_detail")[0]["response_optional_fields"] == "item_list,total_amount"
        assert (await app.client.get(ORDER, params={"shop_id": "111", "order_sn": "NOPE00"}, headers=AUTH)).status_code == 404
        assert (await app.client.get(ORDER, params={"shop_id": "111", "order_sn": "x;y"}, headers=AUTH)).status_code == 400


async def test_read_marks_the_chat_read_on_shopee(base, clock):
    shopee = ChatShopee()
    async with running(base, clock, shopee) as app:
        response = await app.client.post(READ, json={"shop_id": "111", "conversation_id": "12345678901234567",
                                                      "last_read_message_id": "2447710987178410353"}, headers=AUTH)
        assert response.status_code == 200, response.text
        assert shopee.bodies == [{"conversation_id": 12345678901234567, "last_read_message_id": "2447710987178410353"}]
        assert (await app.client.post(READ, json={"shop_id": "111", "conversation_id": "x", "last_read_message_id": "1"},
                                      headers=AUTH)).status_code == 400
