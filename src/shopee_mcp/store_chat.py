"""Buyer chat for the operator dashboard: conversations, messages and text replies (Shopee SellerChat API).

Nothing is stored: every call asks Shopee directly. ``execute(api_name, request)`` returns Shopee's raw
answer, as in the other dashboard helpers.
"""
import json
import re

CONVERSATIONS_API = "v2.sellerchat.get_conversation_list"
MESSAGES_API = "v2.sellerchat.get_message"
SEND_API = "v2.sellerchat.send_message"
READ_API = "v2.sellerchat.read_conversation"
ORDER_API = "v2.order.get_order_detail"
ORDER_SN = re.compile(r"[0-9A-Z]{6,32}")
NUMBER = re.compile(r"[1-9][0-9]{0,18}")
CONVERSATION_PAGE = 30
MESSAGE_PAGE = 50


class ChatError(RuntimeError):
    pass


async def _call(execute, api_name, request):
    result = await execute(api_name, request)
    if result.get("error"):
        raise ChatError(f"{result.get('error')}: {result.get('message') or ''}".strip())
    return result.get("response") or {}


def _conversation(row):
    return {"conversation_id": str(row["conversation_id"]), "to_id": str(row["to_id"]),
            "latest_message_id": str(row.get("latest_message_id") or ""),
            "to_name": row.get("to_name") or "", "to_avatar": row.get("to_avatar") or "",
            "unread_count": row.get("unread_count") or 0, "pinned": bool(row.get("pinned")),
            "last_message_type": row.get("latest_message_type") or "",
            "last_message_text": (row.get("latest_message_content") or {}).get("text") or "",
            "last_from_buyer": str(row.get("latest_message_from_id")) == str(row["to_id"]),
            # Shopee gives nanoseconds here.
            "last_message_at": int(row.get("last_message_timestamp") or 0) // 1_000_000}


def _text_of(kind, content, from_shop):
    """The readable text of one message. Shopee has many card types; each keeps its words somewhere else."""
    if content.get("messages"):   # bundle_message, bot_summary_bundle_msg
        return "\n".join(m for m in content["messages"] if isinstance(m, str))
    if kind == "notification":
        return content.get("notification_for_sender" if from_shop else "notification_for_receiver") or ""
    if kind == "faq_liveagent_prompt":
        return next((t.get("text") for t in content.get("live_agent_text") or [] if t.get("text")), "")
    if kind == "first_msg_item_rcmd":
        return (content.get("title") or {}).get("text") or ""
    if kind == "track_rr_status_card":
        return (content.get("card_title_for_sender" if from_shop else "card_title_for_receiver") or {}).get("text") or ""
    if kind == "out_of_stock_reminder_card":
        return "Stok habis: " + ((content.get("product_info") or {}).get("name") or "")
    if kind == "faq_type_bot_item_comparison":
        return content.get("comparison_summary") or ""
    if kind == "voucher":
        return f"Voucher {content.get('voucher_code') or ''}".strip()
    return content.get("text") or ""


def _message(row, shop_id):
    content = row.get("content") or {}
    kind = row.get("message_type") or ""
    from_shop = str(row.get("from_shop_id")) == shop_id
    item_id = content.get("item_id") or (content.get("product_info") or {}).get("item_id")
    order = content.get("order_detail") or {}
    return {"message_id": str(row["message_id"]), "type": kind, "from_shop": from_shop,
            "text": _text_of(kind, content, from_shop),
            "image_url": (content.get("url") if kind == "image" else content.get("image_url")) or "",
            "video_url": content.get("video_url") or "",
            "item_id": str(item_id) if item_id else "",
            "order_sn": content.get("order_sn") or "",
            "order_title": order.get("order_title") or "",
            # Shopee gives seconds here.
            "created_at": int(row.get("created_timestamp") or 0) * 1000}


async def list_conversations(execute, *, unread=False, cursor=""):
    """Newest first. ``cursor`` is the ``next_cursor`` of the previous page."""
    # "older" walks back from now (or from the cursor). "latest" walks forward from the oldest chats.
    request = {"direction": "older", "type": "unread" if unread else "all", "page_size": CONVERSATION_PAGE}
    if cursor:
        request["next_timestamp_nano"] = cursor
    response = await _call(execute, CONVERSATIONS_API, request)
    page = response.get("page_result") or {}
    more = bool(page.get("more"))
    return {"conversations": [_conversation(row) for row in response.get("conversations") or []],
            "next_cursor": str((page.get("next_cursor") or {}).get("next_message_time_nano") or "") if more else ""}


async def list_messages(execute, shop_id, conversation_id, *, offset="", latest_message_id=""):
    """Newest first. ``offset`` is the ``next_offset`` of the previous page.

    A chat that holds only one card (an order or product card, a bot prompt) comes back empty from a plain
    request; asking for its latest message by id returns it.
    """
    request = {"conversation_id": conversation_id, "page_size": MESSAGE_PAGE}
    if offset:
        request["offset"] = offset
    response = await _call(execute, MESSAGES_API, request)
    rows = response.get("messages") or []
    if not rows and not offset and latest_message_id:
        response = await _call(execute, MESSAGES_API, {"conversation_id": conversation_id,
                                                       "message_id_list": json.dumps([int(latest_message_id)])})
        rows = response.get("messages") or []
    next_offset = str((response.get("page_result") or {}).get("next_offset") or "")
    return {"messages": [_message(row, shop_id) for row in rows],
            "next_offset": next_offset if rows and next_offset not in ("", "0") else ""}


async def send_text(execute, shop_id, to_id, text):
    response = await _call(execute, SEND_API, {"to_id": to_id, "message_type": "text", "content": {"text": text}})
    return {"message_id": str(response.get("message_id") or ""), "type": "text", "from_shop": True, "text": text,
            "image_url": "", "video_url": "", "item_id": "", "order_sn": "", "order_title": "",
            "created_at": int(response.get("created_timestamp") or 0) * 1000}


async def order_card(execute, order_sn):
    """What an order card in a chat shows: status, total and the items with their photos. ``None`` if Shopee has no such order."""
    response = await _call(execute, ORDER_API, {"order_sn_list": order_sn,
                                                "response_optional_fields": "item_list,total_amount"})
    order = next(iter(response.get("order_list") or []), None)
    if order is None:
        return None
    return {"order_sn": order["order_sn"], "status": order.get("order_status") or "",
            "total": round(order.get("total_amount") or 0), "created_at": int(order.get("create_time") or 0) * 1000,
            "items": [{"name": item.get("item_name") or "", "variant": item.get("model_name") or "",
                       "qty": item.get("model_quantity_purchased") or 0,
                       "price": round(item.get("model_discounted_price") or 0),
                       "image_url": (item.get("image_info") or {}).get("image_url") or ""}
                      for item in order.get("item_list") or []]}


async def mark_read(execute, conversation_id, last_read_message_id):
    """Marks the chat read on Shopee up to that message, so Seller Centre drops its unread count too."""
    await _call(execute, READ_API, {"conversation_id": conversation_id, "last_read_message_id": last_read_message_id})
