"""One locked psql transaction per owner in a dedicated local trial."""
from contextlib import contextmanager
import json
import re
import subprocess

from check_databases import require
from local_env import DATABASES
from trial_store import JOURNALS, KEYS, fixtures


def transaction(container, owner, tables):
    require(owner in DATABASES and re.fullmatch("[0-9a-f]{64}", container), "Unknown database")
    return locked_psql(["docker", "exec", "-i", "--user", "postgres", container, "psql"], owner, tables)


@contextmanager
def locked_psql(prefix, owner, tables, *, allow_reads=False):
    require(owner in DATABASES and tables and set(tables) <= KEYS.keys(), "Unknown database or tables")
    lock_mode = "SHARE ROW EXCLUSIVE" if allow_reads else "ACCESS EXCLUSIVE"
    command = [*prefix, "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", owner]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        def query(sql):
            # Each call returns exactly one JSON value. A failed statement closes
            # the session and PostgreSQL rolls back its open transaction.
            proc.stdin.write((sql + "\n").encode())
            proc.stdin.flush()
            line = proc.stdout.readline()
            require(line, f"{owner}: SQL session ended unexpectedly")
            return json.loads(line)

        try:
            names = ", ".join("public." + name for name in ("schema_migrations", *tables))
            identity = query(f"""
                BEGIN;
                SET LOCAL ROLE {owner}_owner;
                SET LOCAL search_path = pg_catalog;
                SET LOCAL lock_timeout = '4s';
                SET LOCAL statement_timeout = '15s';
                SET LOCAL idle_in_transaction_session_timeout = '90s';
                LOCK TABLE {names} IN {lock_mode} MODE;
                SELECT jsonb_build_object(
                    'db', current_database(), 'role', current_user,
                    'owner', (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database()),
                    'extra_db', EXISTS (SELECT FROM pg_database
                                        WHERE datname NOT IN (current_database(), 'template0', 'template1', 'postgres')),
                    'extra_schema', EXISTS (SELECT FROM pg_namespace WHERE nspname NOT IN
                                            ('public', 'information_schema') AND nspname !~ '^pg_'),
                    'tables', (SELECT jsonb_object_agg(tablename, tableowner)
                               FROM pg_tables WHERE schemaname='public'),
                    'versions', (SELECT jsonb_object_agg(version, instance_id) FROM public.schema_migrations)
                );
            """)
            role = owner + "_owner"
            require(identity["db"] == owner and identity["role"] == identity["owner"] == role
                    and not identity["extra_db"] and not identity["extra_schema"]
                    and identity["tables"] == dict.fromkeys(("schema_migrations", *tables), role)
                    and set(identity["versions"]) == {"1", "2"}, f"{owner}: unexpected ownership or schema")
            yield query, identity["versions"]
        finally:
            # Closing the input without COMMIT also rolls back on interruption.
            proc.stdin.close()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise


def read(query, tables):
    pairs = [f"'{t}', (SELECT COALESCE(jsonb_agg(r ORDER BY {', '.join(KEYS[t])}), '[]'::jsonb) "
             f"FROM public.{t} r)" for t in tables]
    return query("SELECT jsonb_build_object(" + ", ".join(pairs) + ");")


def statement(table, rows, mode):
    require(table in KEYS and rows and mode in ("restore", "refill"), "Unsafe batch")
    # Pass values as encoded data. Only fixed identifiers enter SQL text.
    if table in JOURNALS.values():
        require(mode == "restore", "Refill cannot remove records")
        rows = [r["idempotency_key"] for r in rows]
    payload = fixtures.encode(rows).hex()
    source = f"convert_from(decode('{payload}', 'hex'), 'UTF8')::jsonb"
    if table in JOURNALS.values():
        return (f"DELETE FROM public.{table} WHERE idempotency_key IN "
                f"(SELECT jsonb_array_elements_text({source}))")
    insert = (f"INSERT INTO public.{table} SELECT * FROM "
              f"jsonb_populate_recordset(NULL::public.{table}, {source})")
    if mode == "restore" and table == "stock":
        insert += " ON CONFLICT (product_id, store_id) DO UPDATE SET quantity=excluded.quantity"
    return insert


def apply(queries, expected, changes, mode):
    for owner, tables in expected.items():
        for table in tables:
            if table in changes:
                rows = changes[table]
                sql = statement(table, rows, mode)
                count = queries[owner](f"WITH modified AS ({sql} RETURNING 1) SELECT count(*) FROM modified;")
                require(count == len(rows), f"{owner}: unexpected row count")
