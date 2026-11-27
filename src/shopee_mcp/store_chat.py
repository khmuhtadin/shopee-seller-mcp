"""Buyer chat for the operator dashboard: conversations, messages and text replies (Shopee SellerChat API).

Nothing is stored: every call asks Shopee directly. ``execute(api_name, request)`` returns Shopee's raw
answer, as in the other dashboard helpers.
"""
import re

CONVERSATIONS_API = "v2.sellerchat.get_conversation_list"
MESSAGES_API = "v2.sellerchat.get_message"
SEND_API = "v2.sellerchat.send_message"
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
            "to_name": row.get("to_name") or "", "to_avatar": row.get("to_avatar") or "",
            "unread_count": row.get("unread_count") or 0, "pinned": bool(row.get("pinned")),
            "last_message_type": row.get("latest_message_type") or "",
            "last_message_text": (row.get("latest_message_content") or {}).get("text") or "",
            "last_from_buyer": str(row.get("latest_message_from_id")) == str(row["to_id"]),
            # Shopee gives nanoseconds here.
            "last_message_at": int(row.get("last_message_timestamp") or 0) // 1_000_000}


def _message(row, shop_id):
    content = row.get("content") or {}
    text = content.get("text") or "\n".join(m for m in content.get("messages") or [] if isinstance(m, str))
    return {"message_id": str(row["message_id"]), "type": row.get("message_type") or "",
            "from_shop": str(row.get("from_shop_id")) == shop_id, "text": text,
            "image_url": (content.get("url") or content.get("thumb_url") or "") if row.get("message_type") == "image" else "",
            "item_id": str(content["item_id"]) if content.get("item_id") else "",
            "order_sn": content.get("order_sn") or "",
            # Shopee gives seconds here.
            "created_at": int(row.get("created_timestamp") or 0) * 1000}


async def list_conversations(execute, *, unread=False, cursor=""):
    """Newest first. ``cursor`` is the ``next_cursor`` of the previous page."""
    request = {"direction": "latest", "type": "unread" if unread else "all", "page_size": CONVERSATION_PAGE}
    if cursor:
        request.update(direction="older", next_timestamp_nano=cursor)
    response = await _call(execute, CONVERSATIONS_API, request)
    page = response.get("page_result") or {}
    more = bool(page.get("more"))
    return {"conversations": [_conversation(row) for row in response.get("conversations") or []],
            "next_cursor": str((page.get("next_cursor") or {}).get("next_message_time_nano") or "") if more else ""}


async def list_messages(execute, shop_id, conversation_id, *, offset=""):
    """Newest first. ``offset`` is the ``next_offset`` of the previous page."""
    request = {"conversation_id": conversation_id, "page_size": MESSAGE_PAGE}
    if offset:
        request["offset"] = offset
    response = await _call(execute, MESSAGES_API, request)
    rows = response.get("messages") or []
    next_offset = str((response.get("page_result") or {}).get("next_offset") or "")
    return {"messages": [_message(row, shop_id) for row in rows],
            "next_offset": next_offset if rows and next_offset not in ("", "0") else ""}


async def send_text(execute, shop_id, to_id, text):
    response = await _call(execute, SEND_API, {"to_id": to_id, "message_type": "text", "content": {"text": text}})
    return {"message_id": str(response.get("message_id") or ""), "type": "text", "from_shop": True, "text": text,
            "image_url": "", "item_id": "", "order_sn": "",
            "created_at": int(response.get("created_timestamp") or 0) * 1000}
