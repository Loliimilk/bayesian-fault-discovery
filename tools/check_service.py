"""Run a single store service with its owner database in a disposable project."""
from pathlib import Path
import secrets
import shutil
import sys
import tempfile

from check_databases import disposable_stack, require
from local_env import ROOT

sys.path.insert(0, str(ROOT))
from apps.store import fixtures


def check_service(owner, expected, checks):
    if owner not in ("inventory", "pricing"):
        raise ValueError("Unsupported service")
    project = "bfdcheck" + secrets.token_hex(8)
    print("Disposable project", project, flush=True)
    with tempfile.TemporaryDirectory(prefix=project) as tmp:
        folder = Path(tmp)
        overlay = f"compose.{owner}.yaml"
        for name in ("compose.yaml", overlay):
            shutil.copyfile(ROOT / name, folder / name)
        shutil.copytree(ROOT / "infra/postgres", folder / "infra/postgres")
        store = folder / "apps/store"
        store.mkdir(parents=True)
        for name in ("Dockerfile.service", ".dockerignore", "requirements.lock", "database.py",
                     "fixtures.py", "migration.py", "service_db.py", "http_service.py",
                     f"migrate_{owner}.py", f"{owner}.py"):
            shutil.copyfile(ROOT / "apps/store" / name, store / name)
        shutil.copytree(ROOT / "apps/store/seed", store / "seed")
        probe = (ROOT / f"tests/{owner}_probe.py").read_bytes()
        database = owner + "-db"

        with disposable_stack(folder, project, overlay) as (docker, compose):
            def run(*args, stdin=None):
                return docker(*compose, *args, stdin=stdin)

            def verify(mode):
                result = run("exec", "-T", owner, "python", "-B", "-", mode, expected, stdin=probe)
                print(result.decode().strip(), flush=True)

            def sql(statement):
                return run("exec", "-T", "--user", "postgres", database, "psql", "-XAt",
                           "-v", "ON_ERROR_STOP=1", "-d", owner, stdin=statement.encode())

            def repeat_migration():
                run("run", "--rm", "--no-deps", owner + "-init")

            run("up", "--build", "--wait", "--wait-timeout", "120", owner)
            running = run("ps", "--services", "--status", "running").decode().split()
            require(set(running) == {owner, database}, "Unexpected running services")
            verify("baseline")
            checks(verify, sql, repeat_migration)
            run("stop", database)
            verify("offline")
            run("up", "--wait", "--wait-timeout", "90", database)
            verify("recovered")
            run("logs", "--no-color")
