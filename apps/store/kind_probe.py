"""Check a single application role against the five private endpoints."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys


def expected_rows(owner):
    raw = Path(owner + ".json").read_bytes()
    manifest = json.loads(Path("manifest.json").read_bytes())
    if sha256(raw).hexdigest() != manifest["owners"][owner]["sha256"]:
        raise ValueError("Invalid snapshot")
    tables = json.loads(raw)
    if owner == "inventory":
        ids = sorted({row["product_id"] for row in tables["stock"]})
        tables["product_ids"] = [{"id": sku} for sku in ids]
    return tables


def canonical(rows):
    return sorted(json.dumps(row, sort_keys=True) for row in rows)


def inspect(db, owner, expected):
    from psycopg import sql

    version = db.info.server_version
    if version // 10000 != 16:
        raise ValueError("Unexpected PostgreSQL version")
    if db.execute("""
        SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE pg_get_userbyid(nspowner) = current_user)
            OR pg_has_role(current_user, %s, 'MEMBER')
    """, (owner + "_owner",)).fetchone()[0]:
        raise ValueError("Application can act as an owner")
    tables = db.execute("SELECT tablename, tableowner FROM pg_tables WHERE schemaname='public'").fetchall()
    if dict(tables) != dict.fromkeys([*expected, "schema_migrations"], owner + "_owner"):
        raise ValueError("Unexpected tables or ownership")
    for name, rows in expected.items():
        query = sql.SQL("SELECT to_jsonb(t) FROM public.{} t LIMIT %s").format(sql.Identifier(name))
        if canonical(row[0] for row in db.execute(query, (len(rows) + 1,))) != canonical(rows):
            raise ValueError("Unexpected initial rows")
    history = db.execute("SELECT version, instance_id::text FROM public.schema_migrations").fetchall()
    if sorted(v for v, _ in history) != [1, 2]:
        raise ValueError("Invalid migration history")
    return {"server": version, "versions": dict(history),
            "rows": {name: len(rows) for name, rows in expected.items()}}


def baseline_check(owner, expected):
    from database import connect

    with connect(host=os.environ["PGHOST"], database=owner, user=owner + "_app",
                 password_file=f"/run/secrets/{owner}_app") as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        db.execute("SET LOCAL statement_timeout = '3s'")
        result = inspect(db, owner, expected)
        result["epoch"] = db.execute("SELECT extract(epoch FROM clock_timestamp())::float8").fetchone()[0]
        return result


def main():
    owner = os.environ["PGDATABASE"]
    if sys.argv[1:] == ["--baseline"]:
        try:
            print(json.dumps(baseline_check(owner, json.load(sys.stdin))))
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}))
        return

    from database import connect
    from db_probe import probe

    targets = json.loads(sys.argv[1])
    access = probe(targets, owner)
    with connect(host=targets[owner], database=owner, user=owner + "_app",
                 password_file=f"/run/secrets/{owner}_app") as db:
        state = inspect(db, owner, expected_rows(owner))
    print(json.dumps({"owner": owner, **access, **state}, sort_keys=True))


if __name__ == "__main__":
    main()
