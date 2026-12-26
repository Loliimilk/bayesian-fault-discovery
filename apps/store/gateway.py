"""Serve the storefront and forward the four public store operations."""
import os
from pathlib import Path

from downstream import exchange, unavailable
from http_service import KeyedRoute, StaticAsset, identifier, invalid, serve


SOCKET_TIMEOUT = 4
MAX_REPLY = 1024 * 1024


def asset(filename, mime):
    # Load fixed filenames at startup. Request paths never reach the filesystem.
    content = StaticAsset((Path(__file__).parent / "storefront" / filename).read_bytes(), mime)

    def read(query, body):
        if query:
            raise invalid()
        return 200, content

    return read


def forward(service, address, path, body=None, key=None):
    status, payload = exchange(service, address, path, body, key,
                               timeout=SOCKET_TIMEOUT, relay_limit=MAX_REPLY)
    expected = 200 if body is None else 201
    if status != expected and not 400 <= status < 600:
        raise unavailable(service)
    return status, payload


def routes(catalog, order):
    def cities(query, body):
        if query:
            raise invalid()
        return forward("Catalog", catalog, "/api/cities")

    def by_city(path):
        def read(query, body):
            if set(query) != {"city_id"} or len(query["city_id"]) != 1:
                raise invalid()
            city = identifier(query["city_id"][0])
            return forward("Catalog", catalog, path + "?city_id=" + city)
        return read

    def checkout(query, body, key):
        if query:
            raise invalid()
        return forward("Order", order, "/api/orders", body, key)

    return {
        ("GET", "/"): asset("index.html", "text/html"),
        ("GET", "/styles.css"): asset("styles.css", "text/css"),
        ("GET", "/app.js"): asset("app.js", "text/javascript"),
        ("GET", "/checkout.mjs"): asset("checkout.mjs", "text/javascript"),
        ("GET", "/api/cities"): cities,
        ("GET", "/api/stores"): by_city("/api/stores"),
        ("GET", "/api/products"): by_city("/api/products"),
        ("POST", "/api/orders"): KeyedRoute(checkout, keep_json=True),
    }


if __name__ == "__main__":
    api = routes((os.environ["CATALOG_HOST"], 8080), (os.environ["ORDER_HOST"], 8080))
    serve("gateway", api, lambda: True)
