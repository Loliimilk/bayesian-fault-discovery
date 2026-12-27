"""Validate a locked trial snapshot and plan owner-local changes."""
from hashlib import sha256
import json
import os
import sys

from check_databases import require
from local_env import DATABASES, ROOT

sys.path.insert(0, str(ROOT / "apps/store"))
import fixtures
from journal_audit import order_summary, payment_summary


KEYS = {
    "products": ("id",), "prices": ("product_id",), "cities": ("id",), "stores": ("id",),
    "product_ids": ("id",), "stock": ("product_id", "store_id"),
    "orders": ("idempotency_key",), "authorizations": ("idempotency_key",),
}
JOURNALS = {"order": "orders", "payment": "authorizations"}


def baseline():
    owners, manifest = fixtures.generate()
    pinned = json.loads((fixtures.SEED / "manifest.json").read_bytes())
    require(fixtures.encode(manifest) == fixtures.encode(pinned), "Unverified fixture")
    # Include the derived foreign key table, before inserting any stock.
    inventory = owners["inventory"]
    stock = inventory.pop("stock")
    inventory["product_ids"] = [{"id": sku} for sku in sorted({r["product_id"] for r in stock})]
    inventory["stock"] = stock
    return owners, manifest


def save(path, data):
    raw = fixtures.encode(data)
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    require(path.read_bytes() == raw, "Export verification failed")
    return sha256(raw).hexdigest()


def index(table, rows):
    result = {tuple(row[k] for k in KEYS[table]): row for row in rows}
    require(len(result) == len(rows), f"Duplicate {table} keys")
    return result


def audit(state, keys, body):
    orders = state["order"]["orders"]
    payments = state["payment"]["authorizations"]
    for owner, table in JOURNALS.items():
        require(all(k in keys for k, in index(table, state[owner][table])), "Unowned journal key")
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    for row in orders:
        require(row["status"] in ("failed", "confirmed"), "Unresolved order")
        require(fixtures.encode(row["request"]) == fixtures.encode(body)
                and row["fingerprint"] == sha256(canonical).hexdigest(), "Unexpected checkout")
        if row["status"] == "failed":
            require(row["http_status"] in (404, 409, 503, 504) and row["authorization_id"] is None
                    and row["quote"] is None and isinstance(row["response"].get("error"), dict),
                    "Invalid pre-authorization failure")
    left, right = order_summary(orders), payment_summary(payments)
    require(left["counts"]["confirmed"] == right["counts"]["authorized"]
            and left["digest"] == right["digest"], "Unmatched authorizations")
    return {"order": left, "payment": right}


def plan(state, expected, mode, keys, body):
    """Check all owners before allowing even one write."""
    require(mode in ("inspect", "refill", "restore"), "Unknown maintenance mode")
    require(set(state) == set(expected) == set(DATABASES), "Wrong owner set")
    summary = audit(state, keys, body)
    changes = {}
    for owner, tables in expected.items():
        require(set(state[owner]) == set(tables), "Unexpected owner tables")
        for table, rows in tables.items():
            current = index(table, state[owner][table])
            if owner in JOURNALS:
                if mode == "restore" and current:
                    changes[table] = list(current.values())
                continue
            target = index(table, rows)
            require(current.keys() <= target.keys(), f"Foreign rows in {table}")
            batch = []
            for key, row in target.items():
                if key not in current:
                    require(mode != "inspect", f"Missing rows in {table}")
                    batch.append(row)
                elif fixtures.encode(current[key]) != fixtures.encode(row):
                    require(table == "stock" and mode == "restore"
                            and set(current[key]) == set(row), f"Changed row in {table}")
                    batch.append(row)
            if batch:
                changes[table] = batch
    return summary, changes


def verify(state, expected, manifest, *, references_only=False):
    """Compare every column in fixture order, independently of SQL row order."""
    hashes = {}
    require(set(state) == set(expected), "Wrong owner set")
    for owner, tables in expected.items():
        if references_only and owner in JOURNALS:
            continue
        actual = {}
        require(set(state[owner]) == set(tables), "Wrong tables")
        for table, rows in tables.items():
            target = index(table, rows)
            found = index(table, state[owner][table])
            require(found.keys() == target.keys(), f"Wrong {table} keys")
            actual[table] = [found[k] for k in target]
        if owner == "inventory":
            require(actual.pop("product_ids") == tables["product_ids"], "Wrong product IDs")
        hashes[owner] = fixtures.digest(actual)
        require(hashes[owner] == manifest["owners"][owner]["sha256"], f"Wrong {owner} checksum")
    return hashes
