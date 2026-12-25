"""Check the published v1 examples without importing a service or using the network."""
import json
from pathlib import Path
import unittest
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate field in contract JSON")
    return fields


def read_json(path):
    return json.loads((ROOT / path).read_text(encoding="utf-8"), object_pairs_hook=unique_fields)


REGISTRY = read_json("contracts/targets.json")
HTTP = read_json("contracts/http.json")
ROUTES = HTTP["routes"]
GRAPH = read_json("tests/fixtures/store-11-v1.graph.json")
SERVICES = ("gateway", "catalog", "inventory", "pricing", "order", "payment")
DATABASES = tuple(name + "-db" for name in SERVICES[1:])


class TargetTests(unittest.TestCase):
    def test_versioned_coordinates_and_owners(self):
        self.assertEqual(set(REGISTRY), {"profile", "entrypoint", "interfaces", "targets"})
        self.assertEqual(REGISTRY["profile"], "store-11-v1")
        self.assertEqual(REGISTRY["entrypoint"], "gateway")
        targets = REGISTRY["targets"]
        self.assertEqual(tuple(t["name"] for t in targets), SERVICES + DATABASES)
        for target in targets:
            name = target["name"]
            if name in SERVICES:
                self.assertEqual(target, {"name": name, "role": "http"})
            else:
                self.assertEqual(target, {"name": name, "role": "postgresql",
                                          "owner": name.removesuffix("-db")})

    def test_probes_and_ports(self):
        interfaces = REGISTRY["interfaces"]
        self.assertEqual(set(interfaces), {"http", "postgresql"})
        self.assertEqual(HTTP["api_version"], "v1")
        self.assertEqual(interfaces["http"], {
            "api_version": HTTP["api_version"], "port": 8080, "management_port": 9090,
            "liveness": "/healthz", "readiness": "/readyz", "metrics": "/metrics",
        })
        self.assertEqual(interfaces["postgresql"], {
            "port": 5432, "liveness": "process", "readiness": "pg_isready",
            "owner_check": "SELECT 1",
        })

    def test_measured_paths_cover_the_expected_edges(self):
        # Count only the two benchmark operations, excluding setup and reconciliation.
        paths = {
            "browse": ("browse", "catalog_availability", "prices"),
            "checkout": ("checkout", "order_availability", "quote", "authorize"),
        }
        self.assertEqual(set(GRAPH), set(paths))
        for operation, names in paths.items():
            with self.subTest(operation=operation):
                edges = [ROUTES[name]["via"] for name in names]
                owners = {destination for _, destination in edges}
                sql = [[t["owner"], t["name"]] for t in REGISTRY["targets"]
                       if t.get("owner") in owners]
                self.assertEqual(set(GRAPH[operation]), {"http", "sql"})
                self.assertCountEqual(edges, GRAPH[operation]["http"])
                self.assertCountEqual(sql, GRAPH[operation]["sql"])

    def test_diagram_and_all_routes_agree_with_the_fixture(self):
        svg = ElementTree.parse(ROOT / "docs/architecture.svg")
        for protocol, group, count in (("http", "calls", 7), ("sql", "queries", 5)):
            edges = {tuple(edge) for path in GRAPH.values() for edge in path[protocol]}
            self.assertEqual(len(edges), count)
            elements = svg.findall(f".//{{*}}g[@class='{group}']/{{*}}path")
            self.assertCountEqual([p.attrib["id"] for p in elements],
                                  [f"{src}-to-{dst}" for src, dst in edges])
            if protocol == "http":
                actual = set()
                for route in ROUTES.values():
                    via = route["via"]
                    actual.update(zip(via, via[1:]))
                self.assertEqual(actual, edges)


class ExchangeTests(unittest.TestCase):
    def test_routes_and_boundaries(self):
        # Pin the path and permitted service chain for each v1 exchange.
        self.assertEqual(set(HTTP), {"api_version", "routes", "errors"})
        expected = {
            "cities": ("GET", "/api/cities", "gateway catalog inventory"),
            "stores": ("GET", "/api/stores?city_id=seattle", "gateway catalog inventory"),
            "browse": ("GET", "/api/products?city_id=seattle", "gateway catalog"),
            "checkout": ("POST", "/api/orders", "gateway order"),
            "catalog_availability": ("POST", "/internal/availability", "catalog inventory"),
            "prices": ("POST", "/internal/prices", "catalog pricing"),
            "order_availability": ("POST", "/internal/availability", "order inventory"),
            "quote": ("POST", "/internal/quotes", "order pricing"),
            "authorize": ("POST", "/internal/authorizations", "order payment"),
            "lookup": ("GET", "/internal/authorizations", "order payment"),
        }
        self.assertEqual(set(ROUTES), set(expected))
        for name, (method, path, chain) in expected.items():
            with self.subTest(name=name):
                route = ROUTES[name]
                self.assertEqual((route["method"], route["path"], route["via"]),
                                 (method, path, chain.split()))
                self.assertEqual(route["status"], 201 if name in {"checkout", "authorize"} else 200)
                fields = {"method", "path", "via", "status", "response"}
                if method == "POST":
                    fields.add("request")
                if name in {"checkout", "authorize", "lookup"}:
                    fields.add("headers")
                self.assertEqual(set(route), fields)

    def test_city_and_store_membership(self):
        city, = ROUTES["cities"]["response"]
        stores = ROUTES["stores"]["response"]
        self.assertEqual(city["id"], "seattle")
        self.assertEqual(city["store_count"], len(stores))
        self.assertCountEqual([s["id"] for s in stores], ["sea-ballard", "sea-northgate"])
        for key in ("name", "region", "timezone"):
            self.assertTrue(city[key].strip())
        for store in stores:
            self.assertEqual(store["city_id"], city["id"])
            for key in ("name", "address", "hours"):
                self.assertTrue(store[key].strip())

    def test_catalog_joins_complete_batches_by_id(self):
        products = ROUTES["browse"]["response"]
        ids = [p["id"] for p in products]
        self.assertEqual(ids, ["summit-x", "summit-mini"])
        for route, fields in (("catalog_availability", ("available_units",)),
                              ("prices", ("price_cents", "list_price_cents"))):
            batch = ROUTES[route]
            request = {"product_ids": ids}
            if route == "catalog_availability":
                request["city_id"] = "seattle"
            self.assertEqual(batch["request"], request)
            self.assertCountEqual(batch["response"], [
                {"product_id": p["id"], **{key: p[key] for key in fields}} for p in products
            ])
        for p in products:
            self.assertTrue(p["name"].strip() and p["category"].strip())
            self.assertGreater(p["price_cents"], 0)
            self.assertGreaterEqual(p["list_price_cents"], p["price_cents"])
        self.assertEqual((products[0]["price_cents"], products[0]["list_price_cents"]), (69999, 84999))

    def test_amounts_and_counts_are_integers(self):
        # Python considers True equal to 1 and 0.0 equal to 0. Neither is an integer on the wire.
        def check(value):
            if isinstance(value, list):
                for item in value:
                    check(item)
            elif isinstance(value, dict):
                for key, item in value.items():
                    if key.endswith("_cents") or key in {"quantity", "available_units", "store_count"}:
                        self.assertIs(type(item), int, key)
                        self.assertGreaterEqual(item, 0, key)
                    check(item)

        check(ROUTES)

    def test_checkout_uses_inventory_and_server_quote(self):
        order = ROUTES["checkout"]
        items = [{"product_id": "summit-x", "quantity": 1}]
        self.assertEqual(order["request"], {"city_id": "seattle", "items": items})
        availability = ROUTES["order_availability"]
        self.assertEqual(availability["request"], {"city_id": "seattle", "product_ids": ["summit-x"]})
        stock, = availability["response"]
        self.assertIn(stock, ROUTES["catalog_availability"]["response"])
        self.assertEqual(stock["product_id"], items[0]["product_id"])
        self.assertGreaterEqual(stock["available_units"], items[0]["quantity"])

        self.assertEqual(ROUTES["quote"]["request"], {"items": items})
        prices = {p["product_id"]: p["price_cents"] for p in ROUTES["prices"]["response"]}
        subtotal = sum(prices[i["product_id"]] * i["quantity"] for i in items)
        shipping = 0 if subtotal >= 5000 else 599
        quote = {"currency": "USD", "subtotal_cents": subtotal, "shipping_cents": shipping,
                 "total_cents": subtotal + shipping}
        self.assertEqual(ROUTES["quote"]["response"], quote)
        self.assertEqual(order["response"], {**quote, "order_id": "order-42", "status": "confirmed"})

    def test_payment_and_read_only_lookup_use_the_same_key_and_amount(self):
        checkout, auth, lookup = (ROUTES[name] for name in ("checkout", "authorize", "lookup"))
        headers = checkout["headers"]
        self.assertEqual(set(headers), {"Idempotency-Key"})
        self.assertTrue(headers["Idempotency-Key"].strip())
        self.assertEqual(auth["headers"], headers)
        self.assertEqual(lookup["headers"], headers)
        order = checkout["response"]
        self.assertEqual(auth["request"], {
            "order_id": order["order_id"], "currency": order["currency"],
            "amount_cents": order["total_cents"],
        })
        self.assertEqual(auth["response"], {
            **auth["request"], "authorization_id": "auth-42", "status": "authorized",
        })
        self.assertEqual(lookup["response"], auth["response"])

    def test_error_schema_and_status_codes(self):
        codes = {
            "invalid_request": 400, "unknown_city": 404, "unknown_product": 404,
            "authorization_not_found": 404, "insufficient_stock": 409,
            "idempotency_conflict": 409, "in_progress": 409,
            "internal_error": 500, "dependency_unavailable": 503, "dependency_timeout": 504,
        }
        seen = []
        for example in HTTP["errors"]:
            self.assertEqual(set(example), {"status", "body"})
            self.assertEqual(set(example["body"]), {"error"})
            error = example["body"]["error"]
            self.assertEqual(set(error), {"code", "message"})
            self.assertTrue(error["message"].strip())
            self.assertEqual(example["status"], codes[error["code"]])
            seen.append(error["code"])
        self.assertCountEqual(seen, list(codes))


if __name__ == "__main__":
    unittest.main()
