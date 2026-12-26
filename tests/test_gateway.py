"""Check the Gateway allowlist and one-shot forwarding over loopback HTTP."""
from contextlib import ExitStack
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "apps/store"), str(ROOT / "tools")]
from check_databases import check_gateway
import downstream
import gateway
from http_helpers import listening
from http_service import JsonPayload, KeyedRoute, MAX_BODY


ROUTES = json.loads((ROOT / "contracts/http.json").read_text(encoding="utf-8"))["routes"]
ORDER = ROUTES["checkout"]["path"]
KEY = "Test-Checkout:42"
BODY = json.dumps(ROUTES["checkout"]["request"], indent=2).encode()
RECEIPT = json.dumps(ROUTES["checkout"]["response"], indent=2).encode()
HEADERS = (("Idempotency-Key", KEY),)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.calls = []
        self.reply = (201, JsonPayload(RECEIPT))

        def catalog(name):
            def handle(query, body):
                self.calls.append((name, query))
                return 200, ROUTES[name]["response"]
            return handle

        def checkout(query, body, key):
            self.calls.append(("checkout", query, body, key))
            return self.reply

        catalog_api = {("GET", ROUTES[name]["path"].split("?")[0]): catalog(name)
                       for name in ("cities", "stores", "browse")}
        catalog_host = stack.enter_context(listening(catalog_api))
        order_host = stack.enter_context(listening({("POST", ORDER): KeyedRoute(checkout, keep_json=True)}))
        self.address = stack.enter_context(listening(gateway.routes(catalog_host, order_host)))

    def request(self, path, body=None, headers=(), mime="application/json"):
        client = HTTPConnection(*self.address, timeout=6)
        try:
            client.putrequest("GET" if body is None else "POST", path)
            for name, value in headers:
                client.putheader(name, value)
            if body is not None:
                client.putheader("Content-Type", mime)
                client.putheader("Content-Length", str(len(body)))
            client.endheaders(body)
            with client.getresponse() as response:
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                self.assertEqual(response.headers.get_content_type(), "application/json")
                return response.status, response.read()
        finally:
            client.close()

    def test_storefront_is_local_and_serves_only_the_bundle(self):
        for path, filename, mime in (("/", "index.html", "text/html"),
                                     ("/styles.css", "styles.css", "text/css"),
                                     ("/app.js", "app.js", "text/javascript"),
                                     ("/checkout.mjs", "checkout.mjs", "text/javascript")):
            with self.subTest(path=path):
                client = HTTPConnection(*self.address, timeout=3)
                try:
                    client.request("GET", path)
                    with client.getresponse() as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.getheader("Content-Type"), mime + "; charset=utf-8")
                        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
                        self.assertIn("default-src 'self'", response.getheader("Content-Security-Policy"))
                        self.assertEqual(response.getheader("Cache-Control"), "no-store")
                        self.assertEqual(response.read(), (ROOT / "apps/store/storefront" / filename).read_bytes())
                finally:
                    client.close()
                self.assertEqual(self.request(path + "?file=secret")[0], 400)
                self.assertEqual(self.request(path, b"{}")[0], 404)
        self.assertFalse(self.calls)

    def test_unknown_post_returns_json_even_with_a_body(self):
        status, data = self.request("/checkout.mjs", b"x" * MAX_BODY)
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(data)["error"]["code"], "route_not_found")
        self.assertFalse(self.calls)

    def test_reads_use_catalog_and_pass_the_selected_city(self):
        for name in ("cities", "stores", "browse"):
            example = ROUTES[name]
            status, body = self.request(example["path"])
            self.assertEqual((status, json.loads(body)), (200, example["response"]))
        self.assertEqual(self.calls, [("cities", {}), ("stores", {"city_id": ["seattle"]}),
                                      ("browse", {"city_id": ["seattle"]})])

    def test_order_keeps_original_json_key_and_receipt(self):
        self.assertEqual(self.request(ORDER, BODY, HEADERS), (201, RECEIPT))
        self.assertEqual(self.calls, [("checkout", {}, BODY, KEY)])

    def test_only_the_key_and_content_type_are_passed_to_order(self):
        extra = (("Cookie", "sample=one"), ("X-Forwarded-Host", "example.invalid"))
        with patch.object(downstream, "HTTPConnection") as factory:
            factory.return_value.getresponse.side_effect = TimeoutError
            self.assertEqual(self.request(ORDER, BODY, HEADERS + extra)[0], 504)
            factory.return_value.request.assert_called_once_with(
                "POST", ORDER, BODY, {"Content-Type": "application/json", "Idempotency-Key": KEY})
            self.assertEqual(factory.call_args.kwargs["timeout"], 4)
            factory.return_value.close.assert_called_once()

    def test_application_errors_are_byte_identical_and_never_retried(self):
        for status in (400, 404, 409, 500, 503, 504):
            self.calls.clear()
            raw = b'{ "error": { "code": "example", "message": "Test response." } }'
            self.reply = status, JsonPayload(raw)
            self.assertEqual(self.request(ORDER, BODY, HEADERS), (status, raw))
            self.assertEqual(len(self.calls), 1)

    def test_private_paths_and_wrong_methods_stay_local(self):
        for path in ("/index.html", "/storefront/app.js", "/../gateway.py", "/%2e%2e/.env",
                     "/seed/catalog.json", ORDER, "/healthz", "/metrics", "/readyz", "/.env", "/gateway.py",
                     "/run/secrets/order_app", "/internal/availability", "/internal/authorizations",
                     "/internal/quotes", "/api/products/extra", "/api/cities/"):
            self.assertEqual(self.request(path)[0], 404, path)
        for path in ("/api/cities", "/internal/authorizations"):
            self.assertEqual(self.request(path, b"", HEADERS)[0], 404)
        self.assertFalse(self.calls)

    def test_unknown_and_duplicate_query_parameters_are_rejected(self):
        for path in ("/api/cities?city_id=x", "/api/stores", "/api/stores?city_id=",
                     "/api/products?city_id=x&city_id=y", "/api/products?city_id=x%26extra",
                     "/api/products?city_id=seattle&extra=1"):
            self.assertEqual(self.request(path)[0], 400, path)
        self.assertEqual(self.request(ORDER + "?city_id=x", BODY, HEADERS)[0], 400)
        self.assertFalse(self.calls)

    def test_invalid_key_or_json_never_reaches_order(self):
        for headers in ((), HEADERS * 2, (("Idempotency-Key", "bad key"),)):
            self.assertEqual(self.request(ORDER, BODY, headers)[0], 400)
        for raw in (b"{", b'{"a":1,"a":2}', b"", b"\xff"):
            self.assertEqual(self.request(ORDER, raw, HEADERS)[0], 400)
        self.assertEqual(self.request(ORDER, BODY, HEADERS, "text/plain")[0], 400)
        self.assertFalse(self.calls)

    def test_body_boundary_and_preserved_whitespace(self):
        raw = BODY.ljust(MAX_BODY, b" ")
        self.assertEqual(self.request(ORDER, raw, HEADERS), (201, RECEIPT))
        self.assertEqual(self.request(ORDER, raw + b" ", HEADERS)[0], 400)
        self.assertEqual(self.calls, [("checkout", {}, raw, KEY)])

    def test_redirect_invalid_or_oversized_reply_fails_without_retry(self):
        for reply in ((302, JsonPayload(RECEIPT)), (201, b"not JSON"), (201, JsonPayload(b"{")),
                      (201, JsonPayload(RECEIPT.ljust(1025, b" ")))):
            self.calls.clear()
            self.reply = reply
            with patch.object(gateway, "MAX_REPLY", 1024):
                status, raw = self.request(ORDER, BODY, HEADERS)
            self.assertEqual((status, json.loads(raw)["error"]["code"]), (503, "dependency_unavailable"))
            self.assertEqual(len(self.calls), 1)

    def test_lost_connection_does_not_resend_checkout(self):
        with patch.object(downstream, "HTTPConnection") as factory:
            factory.return_value.getresponse.side_effect = ConnectionResetError
            self.assertEqual(self.request(ORDER, BODY, HEADERS)[0], 503)
            factory.return_value.request.assert_called_once()


class GatewayConfigTests(unittest.TestCase):
    def setUp(self):
        self.project = "bfdcheck0123456789abcdef"
        self.spec = {
            "networks": {"edge": {}}, "build": {"target": "gateway"}, "read_only": True,
            "environment": {"CATALOG_HOST": "catalog", "ORDER_HOST": "order"},
            "ports": [{"host_ip": "127.0.0.1", "target": 8080, "published": "0", "protocol": "tcp"}],
        }
        self.config = {"networks": {"edge": {"name": self.project + "_edge"}},
                       "services": {"gateway": self.spec, "catalog": {"networks": {"default": {}, "edge": {}}},
                                    "order-db": {"networks": {"default": {}}}}}

    def test_only_loopback_and_ephemeral_application_port_in_disposable_project(self):
        check_gateway(self.config, self.project)
        for field, value in (("host_ip", "0.0.0.0"), ("target", 9090), ("published", "8787")):
            with patch.dict(self.spec["ports"][0], {field: value}), self.assertRaises(RuntimeError):
                check_gateway(self.config, self.project)

    def test_reject_unexpected_mounts_credentials_and_database_network(self):
        for field in ("secrets", "volumes", "configs", "network_mode", "privileged"):
            with patch.dict(self.spec, {field: True}), self.assertRaises(RuntimeError):
                check_gateway(self.config, self.project)
        with patch.dict(self.spec["environment"], {"PGHOST": "order-db"}), self.assertRaises(RuntimeError):
            check_gateway(self.config, self.project)
        self.config["services"]["order-db"]["networks"]["edge"] = {}
        with self.assertRaises(RuntimeError):
            check_gateway(self.config, self.project)


if __name__ == "__main__":
    unittest.main()
