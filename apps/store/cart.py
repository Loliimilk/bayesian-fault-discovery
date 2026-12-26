"""Validate the line items shared by Order and Pricing."""
from http_service import invalid, product_ids


def cart(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 80:
        raise invalid()
    ids = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"product_id", "quantity"}:
            raise invalid()
        quantity = item["quantity"]
        if type(quantity) is not int or not 1 <= quantity <= 99:
            raise invalid()
        ids.append(item["product_id"])
    return dict(zip(product_ids(ids), (item["quantity"] for item in items), strict=True))
