"""Exercise Inventory against its own disposable database with no published ports."""
from pathlib import Path
import secrets
import shutil
import sys
import tempfile

from check_databases import disposable_stack, require
from local_env import ROOT

sys.path.insert(0, str(ROOT))
from apps.store import fixtures


def check(folder, project):
    overlay = "compose.inventory.yaml"
    for name in ("compose.yaml", overlay):
        shutil.copyfile(ROOT / name, folder / name)
    shutil.copytree(ROOT / "infra/postgres", folder / "infra/postgres")
    store = folder / "apps/store"
    store.mkdir(parents=True)
    for name in ("Dockerfile.inventory", ".dockerignore", "requirements.lock", "database.py",
                 "fixtures.py", "migrate_inventory.py", "http_service.py", "inventory.py"):
        shutil.copyfile(ROOT / "apps/store" / name, store / name)
    shutil.copytree(ROOT / "apps/store/seed", store / "seed")

    tables = fixtures.generate()[0]["inventory"]
    expected = fixtures.digest({
        "cities": sorted(tables["cities"], key=lambda c: c["id"]),
        "stores": sorted(tables["stores"], key=lambda s: s["id"]),
        "stock": sorted(tables["stock"], key=lambda s: (s["product_id"], s["store_id"])),
    })
    probe = (ROOT / "tests/inventory_probe.py").read_bytes()

    with disposable_stack(folder, project, overlay) as (docker, compose):
        def run(*args, stdin=None):
            return docker(*compose, *args, stdin=stdin)

        def verify(mode):
            result = run("exec", "-T", "inventory", "python", "-B", "-", mode, expected, stdin=probe)
            print(result.decode().strip(), flush=True)

        def sql(statement):
            return run("exec", "-T", "--user", "postgres", "inventory-db", "psql", "-XAt",
                       "-v", "ON_ERROR_STOP=1", "-d", "inventory", stdin=statement.encode())

        run("up", "--build", "--wait", "--wait-timeout", "120", "inventory")
        require(set(run("ps", "--services", "--status", "running").decode().split()) ==
                {"inventory", "inventory-db"}, "Unexpected running services")
        verify("baseline")
        # A controlled zero and an incomplete row are absent from the pinned snapshot.
        sql("""UPDATE stock SET quantity = 0 WHERE product_id = 'summit-x'
               AND store_id IN ('sea-ballard', 'sea-northgate');""")
        run("run", "--rm", "--no-deps", "inventory-init")
        verify("zero")
        sql("DELETE FROM stock WHERE product_id = 'summit-x' AND store_id = 'sea-ballard';")
        verify("incomplete")
        sql("INSERT INTO stock (product_id,store_id,quantity) VALUES ('summit-x','sea-ballard',3);")
        verify("restored")
        run("stop", "inventory-db")
        verify("offline")
        run("up", "--wait", "--wait-timeout", "90", "inventory-db")
        verify("recovered")
        run("logs", "--no-color")


if __name__ == "__main__":
    project = "bfdcheck" + secrets.token_hex(8)
    print("Disposable project", project, flush=True)
    with tempfile.TemporaryDirectory(prefix=project) as tmp:
        check(Path(tmp), project)
