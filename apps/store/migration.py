"""Apply the service schema and verified owner snapshot in one transaction."""
import hashlib
import json
import os
from pathlib import Path

from psycopg import sql

from database import connect


def migrate(db, owner, install, rows):
    role = owner + "_owner"
    identity = db.execute("""
        SELECT datname, pg_get_userbyid(datdba) FROM pg_database
        WHERE datname = current_database()
    """).fetchone()
    if identity != (owner, role):
        raise RuntimeError("Unexpected database or owner")
    db.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
    db.execute("LOCK TABLE public.schema_migrations IN EXCLUSIVE MODE")
    versions = db.execute("SELECT version FROM public.schema_migrations ORDER BY version").fetchall()
    if versions == [(1,), (2,)]:
        return False
    if versions != [(1,)]:
        raise RuntimeError("Unsupported migration history")
    install(db, rows)
    db.execute("INSERT INTO public.schema_migrations (version) VALUES (2)")
    return True


def initialize(owner, install):
    raw = Path(f"{owner}.json").read_bytes()
    manifest = json.loads(Path("manifest.json").read_bytes())
    if hashlib.sha256(raw).hexdigest() != manifest["owners"][owner]["sha256"]:
        raise SystemExit("Fixture checksum mismatch")
    with connect(host=os.environ["PGHOST"], database=os.environ["PGDATABASE"],
                 user="postgres", password_file=f"/run/secrets/{owner}_admin") as connection:
        changed = migrate(connection, owner, install, json.loads(raw))
    print(owner, "migration 2 applied." if changed else "migration 2 already applied.")
