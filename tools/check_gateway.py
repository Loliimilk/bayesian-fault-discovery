"""Check the published loopback interface of a disposable six-service stack."""
from http.client import HTTPConnection
import json

from check_databases import require
from check_service import ROOT, service_stack
from reconcile_orders import reconcile


CITIES = "/api/cities"
STORES = "/api/stores?city_id=seattle"
BROWSE = "/api/products?city_id=seattle"
CHECKOUT = "/api/orders"
KEY = "gateway-checkout-1"
BODY = {"city_id": "seattle", "items": [{"product_id": "summit-x", "quantity": 1}]}


def check(run):
    binding = run("port", "gateway", "8080").decode().strip()
    host, port = binding.split(":")
    require(host == "127.0.0.1" and 0 < int(port) <= 65535, "Expected one loopback port")
    print("Gateway binding:", binding, flush=True)

    def request(path, status, body=None, key=None, code=None):
        client = HTTPConnection(host, int(port), timeout=10)
        try:
            headers = {"Content-Type": "application/json"}
            if key is not None:
                headers["Idempotency-Key"] = key
            data = None if body is None else json.dumps(body).encode()
            client.request("GET" if body is None else "POST", path, data, headers)
            with client.getresponse() as response:
                require(response.status == status, f"{path}: got {response.status}, expected {status}")
                require(response.getheader("Cache-Control") == "no-store", "Unexpected cache policy")
                result = json.load(response)
                if code:
                    require(result["error"]["code"] == code, "Wrong application error")
                return result
        finally:
            client.close()

    probe = (ROOT / "tests/gateway_probe.py").read_bytes()
    print(run("exec", "-T", "gateway", "python", "-B", "-", stdin=probe).decode().strip(), flush=True)
    for path, filename in (("/", "index.html"), ("/styles.css", "styles.css"),
                           ("/app.js", "app.js"), ("/checkout.mjs", "checkout.mjs")):
        client = HTTPConnection(host, int(port), timeout=5)
        try:
            client.request("GET", path)
            with client.getresponse() as response:
                expected = (ROOT / "apps/store/storefront" / filename).read_bytes()
                require(response.status == 200 and response.read() == expected, f"Unexpected asset: {path}")
        finally:
            client.close()
    print("Storefront: HTML, CSS and JavaScript match the working tree.", flush=True)
    for path in ("/index.html", "/healthz", "/readyz", "/metrics", "/internal/prices",
                 "/internal/authorizations", "/gateway.py", "/.env", "/run/secrets/order_app"):
        request(path, 404, code="route_not_found")
    request("/internal/authorizations", 404, {}, KEY, "route_not_found")
    request(CHECKOUT, 400, BODY, code="invalid_request")

    # A fresh checkout must work without any prior catalog request.
    receipt = request(CHECKOUT, 201, BODY, KEY)
    require(receipt["status"] == "confirmed" and receipt["total_cents"] == 69999, "Unexpected order")
    require(request(CHECKOUT, 201, BODY, KEY) == receipt, "Replay changed the order")
    request(CHECKOUT, 409, {**BODY, "city_id": "denver"}, KEY, "idempotency_conflict")
    request(CHECKOUT, 400, {**BODY, "total_cents": 1}, "forged", "invalid_request")
    cities = request(CITIES, 200)
    stores = request(STORES, 200)
    require(len(cities) == 8 and len(stores) == 2, "Location mismatch")
    rows = request(BROWSE, 200)
    require(len(rows) == 80 and rows[0]["id"] == "summit-x" and rows[0]["price_cents"] == 69999,
            "Catalog mismatch")
    request("/api/products?city_id=missing", 404, code="unknown_city")
    print("Public API: one checkout, identical replay, 8 cities, 2 Seattle stores, 80 products.", flush=True)

    run("stop", "pricing")
    require(request(CITIES, 200) == cities and request(STORES, 200) == stores,
            "Pricing outage affected location data")
    request(BROWSE, 503, code="dependency_unavailable")
    failed = request(CHECKOUT, 503, BODY, "offline", "dependency_unavailable")
    require(failed["error"].get("order_status") == "failed", "Missing pre-authorization failure")
    require(request(CHECKOUT, 201, BODY, KEY) == receipt, "Stored receipt unavailable")
    run("up", "--no-deps", "--wait", "--wait-timeout", "90", "pricing")
    require(request(CITIES, 200) == cities and request(STORES, 200) == stores,
            "Location data changed after the Pricing restart")
    require(request(BROWSE, 200) == rows, "Listing did not recover")
    print("Pricing restart: cities, stores and listing match the original responses.", flush=True)
    require(request(CHECKOUT, 503, BODY, "offline") == failed, "Failed attempt was resubmitted")
    report = reconcile(run)
    require(report["settled"] and report["order"]["counts"]["confirmed"] == 1
            and report["order"]["counts"]["failed"] == 1 and report["payment"]["counts"]["authorized"] == 1,
            "Unexpected journal state")
    print("Pricing outage: 503 on both paths. Listing restored. One confirmed, one failed, one payment.")


if __name__ == "__main__":
    with service_stack("gateway") as (run, _):
        check(run)
