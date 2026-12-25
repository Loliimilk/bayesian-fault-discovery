"""Build and verify the five Circuit Harbor datasets without a database."""
import argparse
import hashlib
from itertools import zip_longest
import json
from pathlib import Path


SEED = Path(__file__).with_name("seed")


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field in fixture input")
    return fields


def _read(name):
    text = (SEED / f"{name}.json").read_text(encoding="utf-8")
    return json.loads(text, object_pairs_hook=_unique_fields)


def encode(value):
    """Use exactly the same bytes for file exports and SHA-256 checks."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return (text + "\n").encode("utf-8")


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def _products(categories):
    """Interleave departments and keep product IDs independent of display names."""
    products = []
    groups = zip_longest(*(category["products"] for category in categories))
    for index, group in enumerate(groups):
        for category, model in zip(categories, group, strict=True):
            if model is None:
                continue
            position = len(products)
            photos = category["photos"]
            products.append({
                "id": model["id"],
                "sort_order": position,
                "category": category["category"],
                "name": model["name"],
                "spec": " · ".join(model["specs"]),
                "details": dict(zip(category["fields"], model["specs"], strict=True)),
                "description": model["description"],
                "photo_id": photos[index % len(photos)],
                "rating": (42 + (position * 3 + index) % 8) / 10,
                "reviews": 18 + (position * 37 + 97) % 260,
                "badge": {1: "Best Seller", 3: "New"}.get(position % 11),
            })
    return products


def _stock(product_ids, stores):
    """Generate a row for every pair, including stores with zero units."""
    rows = []
    for i, product_id in enumerate(product_ids):
        for j, store in enumerate(stores):
            signal = (5 * i + 3 * j + len(product_id)) % 10
            units = 0 if signal < 2 else 1 + (2 * signal) % 7
            rows.append({"product_id": product_id, "store_id": store["id"], "quantity": units})
    return rows


def generate():
    """Return fresh owner tables and a manifest for this exact input snapshot."""
    inputs = {name: _read(name) for name in ("catalog", "inventory", "pricing")}
    products = _products(inputs["catalog"])
    ids = [row["id"] for row in products]
    prices = inputs["pricing"]
    if len(ids) != len(set(ids)) or sorted(ids) != sorted(row["product_id"] for row in prices):
        raise ValueError("Each product must have one unique ID and exactly one price")

    locations = inputs["inventory"]
    owners = {
        "catalog": {"products": products},
        "inventory": {**locations, "stock": _stock(ids, locations["stores"])},
        "pricing": {"prices": prices},
        "order": {"orders": []},
        "payment": {"authorizations": []},
    }
    manifest = {
        "profile": "store-11-v1",
        "fixture_version": 1,
        "checkout": {"city_id": "seattle", "items": [{"product_id": "summit-x", "quantity": 1}]},
        "inputs_sha256": digest(inputs),
        "owners": {
            owner: {
                "rows": {name: len(rows) for name, rows in tables.items()},
                "sha256": digest(tables),
            }
            for owner, tables in owners.items()
        },
    }
    manifest["snapshot_sha256"] = digest(manifest)
    return owners, manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="Export verified JSON into a new directory")
    args = parser.parse_args(argv)
    owners, manifest = generate()
    if encode(manifest) != encode(_read("manifest")):
        parser.error("Fixture mismatch. Review the inputs and generator before exporting.")

    if args.output_dir is not None:
        try:
            args.output_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            parser.error("Output path already exists. Choose a new directory.")
        for owner, tables in owners.items():
            (args.output_dir / f"{owner}.json").write_bytes(encode(tables))
        # Publish the completion marker only after every file has been written.
        pending = args.output_dir / ".manifest.tmp"
        pending.write_bytes(encode(manifest))
        pending.rename(args.output_dir / "manifest.json")
    print(json.dumps(manifest, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
