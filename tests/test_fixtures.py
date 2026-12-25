"""Verify the store snapshot offline, including cross-service IDs and exports."""
from collections import Counter
import hashlib
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps.store import fixtures


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


TARGETS = read(ROOT / "contracts/targets.json")
EXAMPLES = read(ROOT / "contracts/http.json")["routes"]
REFERENCE = read(fixtures.SEED / "manifest.json")


class FixtureTests(unittest.TestCase):
    def setUp(self):
        self.owners, self.manifest = fixtures.generate()
        self.products = self.owners["catalog"]["products"]
        self.ids = [product["id"] for product in self.products]
        self.inventory = self.owners["inventory"]
        self.prices = self.owners["pricing"]["prices"]

    def test_owner_boundaries_match_registry(self):
        owners = {t["owner"] for t in TARGETS["targets"] if t["role"] == "postgresql"}
        self.assertEqual(self.manifest["profile"], TARGETS["profile"])
        self.assertEqual(set(self.owners), owners)
        self.assertEqual(set(self.owners["catalog"]), {"products"})
        self.assertEqual(set(self.inventory), {"cities", "stores", "stock"})
        self.assertEqual(set(self.owners["pricing"]), {"prices"})
        self.assertEqual(self.owners["order"], {"orders": []})
        self.assertEqual(self.owners["payment"], {"authorizations": []})

    def test_catalog_order_and_presentation(self):
        self.assertEqual(len(self.products), 80)
        self.assertEqual(len(set(self.ids)), 80)
        self.assertEqual(self.ids[0], "summit-x")
        categories = {p["category"] for p in self.products}
        self.assertEqual(len(categories), 6)
        self.assertEqual({p["category"] for p in self.products[:8]}, categories)
        for index, product in enumerate(self.products):
            self.assertRegex(product["id"], r"^[a-z0-9]+(-[a-z0-9]+)*$")
            self.assertEqual(product["sort_order"], index)
            self.assertEqual(set(product), {
                "id", "sort_order", "name", "category", "description", "spec", "details",
                "photo_id", "rating", "reviews", "badge",
            })
            self.assertEqual(len(product["details"]), 3)
            self.assertTrue(product["description"].strip())
            self.assertIn(product["badge"], (None, "Best Seller", "New"))
            self.assertTrue(0 <= product["rating"] <= 5)

    def test_one_integer_price_pair_per_product(self):
        self.assertCountEqual([row["product_id"] for row in self.prices], self.ids)
        for row in self.prices:
            self.assertEqual(set(row), {"product_id", "price_cents", "list_price_cents"})
            self.assertIs(type(row["price_cents"]), int)
            self.assertIs(type(row["list_price_cents"]), int)
            self.assertTrue(0 < row["price_cents"] <= row["list_price_cents"])

    def test_every_product_store_pair_occurs_once(self):
        cities = self.inventory["cities"]
        stores = self.inventory["stores"]
        stock = self.inventory["stock"]
        city_ids = {city["id"] for city in cities}
        store_ids = {store["id"] for store in stores}
        self.assertEqual((len(cities), len(city_ids)), (8, 8))
        self.assertEqual((len(stores), len(store_ids)), (16, 16))
        self.assertEqual(Counter(s["city_id"] for s in stores), {city: 2 for city in city_ids})
        self.assertCountEqual(
            [(s["product_id"], s["store_id"]) for s in stock],
            itertools.product(self.ids, store_ids),
        )
        for row in stock:
            self.assertEqual(set(row), {"product_id", "store_id", "quantity"})
            self.assertIs(type(row["quantity"]), int)
            self.assertGreaterEqual(row["quantity"], 0)
        self.assertEqual(sum(row["quantity"] == 0 for row in stock), 255)
        self.assertEqual(sum(row["quantity"] for row in stock), 4301)

    def test_seattle_matches_both_client_operations(self):
        checkout = self.manifest["checkout"]
        self.assertEqual(checkout, EXAMPLES["checkout"]["request"])
        city_id = checkout["city_id"]
        stores = [s for s in self.inventory["stores"] if s["city_id"] == city_id]
        self.assertCountEqual(stores, EXAMPLES["stores"]["response"])
        city = next(c for c in self.inventory["cities"] if c["id"] == city_id)
        self.assertEqual([{**city, "store_count": len(stores)}], EXAMPLES["cities"]["response"])

        store_ids = {s["id"] for s in stores}
        units = Counter()
        for row in self.inventory["stock"]:
            if row["store_id"] in store_ids:
                units[row["product_id"]] += row["quantity"]
        prices = {p["product_id"]: p for p in self.prices}
        catalog = {p["id"]: p for p in self.products}
        for example in EXAMPLES["browse"]["response"]:
            sku = example["id"]
            values = {**catalog[sku], **prices[sku], "available_units": units[sku]}
            self.assertEqual({k: values[k] for k in example}, example)
        item, = checkout["items"]
        self.assertGreaterEqual(units[item["product_id"]], item["quantity"])

    def test_each_call_has_independent_tables(self):
        self.owners["order"]["orders"].append({"id": "test"})
        self.owners["payment"]["authorizations"].append({"id": "test"})
        self.inventory["stock"][0]["quantity"] = -1
        self.products[0]["details"].clear()
        clean, manifest = fixtures.generate()
        self.assertEqual(manifest, REFERENCE)
        for owner, tables in clean.items():
            self.assertEqual(fixtures.digest(tables), REFERENCE["owners"][owner]["sha256"])

    def test_input_and_snapshot_hashes(self):
        self.assertEqual(self.manifest, REFERENCE)
        inputs = {k: read(fixtures.SEED / f"{k}.json") for k in ("catalog", "inventory", "pricing")}
        self.assertEqual(fixtures.digest(inputs), REFERENCE["inputs_sha256"])
        snapshot = dict(self.manifest)
        expected = snapshot.pop("snapshot_sha256")
        self.assertEqual(fixtures.digest(snapshot), expected)

    def test_bad_product_references_cannot_be_pinned_as_a_new_snapshot(self):
        inputs = {k: read(fixtures.SEED / f"{k}.json") for k in ("catalog", "inventory", "pricing")}
        prices = inputs["pricing"]
        with patch.object(fixtures, "_read", side_effect=inputs.__getitem__):
            for bad_id in ("unknown-product", prices[1]["product_id"]):
                prices[0]["product_id"] = bad_id
                with self.subTest(product_id=bad_id), self.assertRaisesRegex(ValueError, "exactly one price"):
                    fixtures.generate()


class ExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def export(self, name, seed="1", script=fixtures.__file__):
        return subprocess.run(
            [sys.executable, "-B", script, "--output-dir", name],
            env={**os.environ, "PYTHONHASHSEED": seed}, cwd=self.root, capture_output=True,
        )

    def test_independent_processes_export_identical_files(self):
        for name, seed in (("first", "1"), ("second", "987")):
            result = self.export(name, seed)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), REFERENCE)
            folder = self.root / name
            names = {f"{owner}.json" for owner in REFERENCE["owners"]} | {"manifest.json"}
            self.assertEqual({p.name for p in folder.iterdir()}, names)
            self.assertEqual(read(folder / "manifest.json"), REFERENCE)
            for owner, expected in REFERENCE["owners"].items():
                raw = (folder / f"{owner}.json").read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), expected["sha256"])
                self.assertEqual({k: len(v) for k, v in json.loads(raw).items()}, expected["rows"])
        for path in (self.root / "first").iterdir():
            self.assertEqual(path.read_bytes(), (self.root / "second" / path.name).read_bytes())

    def test_export_never_replaces_existing_directory(self):
        folder = self.root / "existing"
        folder.mkdir()
        marker = folder / "catalog.json"
        marker.write_bytes(b"keep")
        result = self.export(folder.name)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"already exists", result.stderr)
        self.assertEqual(list(folder.iterdir()), [marker])
        self.assertEqual(marker.read_bytes(), b"keep")

    def test_interrupted_manifest_is_never_published(self):
        folder = self.root / "interrupted"
        write = Path.write_bytes

        def interrupt(path, content):
            if path.name == ".manifest.tmp":
                write(path, content[:5])
                raise OSError("interrupted write")
            return write(path, content)

        with patch.object(Path, "write_bytes", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            fixtures.main(["--output-dir", str(folder)])
        self.assertTrue((folder / "inventory.json").is_file())
        self.assertFalse((folder / "manifest.json").exists())

    def test_changed_price_blocks_export_before_writing(self):
        script = shutil.copy(fixtures.__file__, self.root)
        seed = shutil.copytree(fixtures.SEED, self.root / "seed")
        path = seed / "pricing.json"
        prices = read(path)
        prices[0]["price_cents"] += 1
        path.write_bytes(fixtures.encode(prices))
        result = self.export("changed", script=script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Fixture mismatch", result.stderr)
        self.assertFalse((self.root / "changed").exists())


if __name__ == "__main__":
    unittest.main()
