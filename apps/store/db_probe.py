"""Exercise the application roles inside a disposable Compose network."""
import json
import sys

import psycopg

from database import connect


def check_instance(connection, name):
    identity = connection.execute("""
        SELECT current_database(), current_user, pg_get_userbyid(d.datdba),
               r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls OR
               has_schema_privilege('public', 'CREATE') OR
               has_database_privilege('postgres', 'CONNECT') OR
               has_database_privilege('template1', 'CONNECT') OR
               has_table_privilege('public.schema_migrations', 'INSERT,UPDATE,DELETE,TRUNCATE')
        FROM pg_database d, pg_roles r
        WHERE d.datname = current_database() AND r.rolname = current_user
    """).fetchone()
    if identity != (name, name + "_app", name + "_owner", False):
        raise SystemExit(f"Unexpected role, database or privileges for {name}")
    rows = connection.execute("SELECT version, instance_id FROM public.schema_migrations").fetchall()
    if len(rows) != 1 or rows[0][0] != 1:
        raise SystemExit(f"Unexpected migration state for {name}")
    return str(rows[0][1])


def probe(targets):
    instances = {}
    denied = 0
    for db, host in targets.items():
        for owner in targets:
            user = owner + "_app"
            try:
                connection = connect(
                    host=host, database=db, user=user, password_file=f"/run/secrets/{user}",
                )
            except psycopg.OperationalError as exc:
                # libpq can omit SQLSTATE during startup. Check the pinned image's
                # authentication error explicitly. DNS and network failures never count.
                rejected = exc.sqlstate == "28P01" or f'password authentication failed for user "{user}"' in str(exc)
                if db == owner or not rejected:
                    raise SystemExit(f"Connection error for {user} at {host}") from None
                denied += 1
                continue
            with connection:
                if db != owner:
                    raise SystemExit(f"Unexpected cross-service access for {user} at {host}")
                instances[db] = check_instance(connection, db)
    return {"instances": instances, "denied": denied}


if __name__ == "__main__":
    print(json.dumps(probe(json.load(sys.stdin))))
