"""Read-only product detail behind ``GET /api/dashboard/item``.

``fetch_item`` reads one listing with ``v2.product.get_item_base_info`` (and ``get_model_list`` when it has
variants) and returns what a dashboard needs to clone it to another marketplace. Like ``store_sync`` it never
talks to the network itself: ``execute`` is an async callback ``(api_name, request) -> raw Shopee payload``
already bound to one shop. The payload must not be redacted: the image URLs are the point.
"""
from __future__ import annotations

import re

from .store_sync import ITEM_BASE_INFO_API, MODEL_LIST_API, SyncError, _call

ITEM_ID = re.compile(r"[1-9][0-9]*")


def _description(item: dict) -> str:
    if item["description_type"] != "extended":
        return item["description"]
    fields = item["description_info"]["extended_description"]["field_list"]
    return "\n".join(field["text"] for field in fields if field["field_type"] == "text")


def _dimension(item: dict) -> dict | None:
    box = item["dimension"]
    sizes = {"length_cm": box["package_length"], "width_cm": box["package_width"], "height_cm": box["package_height"]}
    return sizes if all(size > 0 for size in sizes.values()) else None


def _model(model_id: str, sku: str, tier_index: list, priced: dict) -> dict:
    return {"model_id": model_id, "sku": sku, "tier_index": tier_index, "price": priced["price_info"][0]["current_price"],
            "stock": priced["stock_info_v2"]["summary_info"]["total_available_stock"]}


async def fetch_item(execute, item_id: str) -> dict | None:
    """The item as a dict, or ``None`` when the shop has no such item."""
    info = await _call(execute, ITEM_BASE_INFO_API, {"item_id_list": [item_id]})
    if not info.get("item_list"):
        return None
    item = info["item_list"][0]
    weight = float(item["weight"])
    variations, models = [], []
    if item["has_model"]:
        listed = await _call(execute, MODEL_LIST_API, {"item_id": item_id})
        variations = [{"name": tier["name"], "options": [{"option": option["option"],
                                                          "image": option.get("image", {}).get("image_url")}
                                                         for option in tier["option_list"]]}
                      for tier in listed["tier_variation"]]
        models = [_model(str(model["model_id"]), model["model_sku"] or item["item_sku"], model["tier_index"], model)
                  for model in listed["model"]]
    else:
        models = [_model("", item["item_sku"], [], item)]
    return {"item_id": item_id, "name": item["item_name"], "description": _description(item),
            "images": item["image"]["image_url_list"], "weight_kg": weight if weight > 0 else None,
            "dimension": _dimension(item), "brand": item["brand"]["original_brand_name"] if item["brand"]["brand_id"] else None,
            "category_id": str(item["category_id"]), "condition": item["condition"],
            "variations": variations, "models": models}
