"""Run a store service and its dependencies in a disposable project."""
from contextlib import contextmanager, nullcontext
from pathlib import Path
import secrets
import shutil
import sys
import tempfile

from check_databases import disposable_stack, require
from local_env import ROOT

sys.path.insert(0, str(ROOT))
from apps.store import fixtures


@contextmanager
def service_stack(owner, *, workspace=None):
    gateway = owner == "gateway"
    if not gateway and owner not in ("inventory", "pricing", "catalog", "payment", "order"):
        raise ValueError("Unsupported service")
    project = "bfdcheck" + secrets.token_hex(8)
    print("Disposable project", project, flush=True)
    if workspace is not None:
        workspace.mkdir(mode=0o700, exist_ok=False)
    with (tempfile.TemporaryDirectory(prefix=project) if workspace is None else nullcontext(workspace)) as tmp:
        folder = Path(tmp)
        dependencies = {
            "gateway": ("inventory", "pricing", "catalog", "payment", "order"),
            "catalog": ("inventory", "pricing"),
            "order": ("inventory", "pricing", "payment"),
        }.get(owner, ())
        owners = dependencies if gateway else (*dependencies, owner)
        overlays = [f"compose.{name}.yaml" for name in (*dependencies, owner)]
        if gateway:
            overlays.append("compose.stack.yaml")
        for name in ("compose.yaml", *overlays):
            shutil.copyfile(ROOT / name, folder / name)
        shutil.copytree(ROOT / "infra/postgres", folder / "infra/postgres")
        store = folder / "apps/store"
        store.mkdir(parents=True)
        modules = [path for app in owners for path in (f"migrate_{app}.py", f"{app}.py")]
        if gateway:
            modules.append("gateway.py")
            (store / "storefront").mkdir()
            modules.extend(["storefront/index.html", "storefront/styles.css",
                            "storefront/app.js", "storefront/checkout.mjs"])
        for name in ("Dockerfile.service", ".dockerignore", "requirements.lock", "database.py",
                     "fixtures.py", "migration.py", "service_db.py", "http_service.py", "store_metrics.py",
                     "cart.py", "downstream.py", "journal_audit.py", "recovery.py", *modules):
            shutil.copyfile(ROOT / "apps/store" / name, store / name)
        shutil.copytree(ROOT / "apps/store/seed", store / "seed")

        with disposable_stack(folder, project, owners, gateway=gateway,
                              retain_on_error=workspace is not None) as (docker, compose):
            def run(*args, stdin=None):
                return docker(*compose, *args, stdin=stdin)

            run("up", "--build", "--wait", "--wait-timeout", "240" if gateway else "120", owner)
            running = run("ps", "--services", "--status", "running").decode().split()
            expected_services = {name for app in owners for name in (app, app + "-db")}
            if gateway:
                expected_services.add("gateway")
            require(set(running) == expected_services, "Unexpected running services")
            yield run, dependencies
            run("logs", "--no-color")
    if workspace is not None:
        shutil.rmtree(workspace)


def check_service(owner, expected, checks):
    probe = (ROOT / f"tests/{owner}_probe.py").read_bytes()
    database = owner + "-db"
    with service_stack(owner) as (run, dependencies):
        def verify(mode):
            result = run("exec", "-T", owner, "python", "-B", "-", mode, expected, stdin=probe)
            print(result.decode().strip(), flush=True)

        def sql(statement):
            return run("exec", "-T", "--user", "postgres", database, "psql", "-XAt",
                       "-v", "ON_ERROR_STOP=1", "-d", owner, stdin=statement.encode())

        def repeat_migration():
            run("run", "--rm", "--no-deps", owner + "-init")

        verify("baseline")
        check_persistence = checks(verify, sql, repeat_migration)
        if check_persistence:
            run("up", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "90", owner)
            check_persistence("recreated")
        for dependency in dependencies:
            run("stop", dependency)
            verify(dependency + "-offline")
            run("up", "--no-deps", "--wait", "--wait-timeout", "90", dependency)
            verify(dependency + "-restored")
        run("stop", database)
        verify("offline")
        run("up", "--wait", "--wait-timeout", "90", database)
        if check_persistence:
            check_persistence("recovered")
        else:
            verify("recovered")
