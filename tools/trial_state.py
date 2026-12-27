"""Reusable maintenance boundary for a newly allocated, single-writer Compose trial."""
from contextlib import contextmanager, ExitStack
import json
import re
import secrets

from check_databases import require
from check_service import service_stack
from check_stack import JOBS, TARGETS
from local_env import DATABASES, ROOT
import trial_sql
from trial_store import baseline, plan, save, verify


WAVES = (("gateway",), ("catalog", "order"), ("inventory", "pricing", "payment"))


def containers(run, project, stopped):
    text = run("ps", "--all", "--no-trunc", "--format", "json").decode()
    rows = json.loads(text) if text.lstrip().startswith("[") else [json.loads(s) for s in text.splitlines()]
    names = TARGETS | JOBS
    require(len(rows) == len(names) and {r["Service"] for r in rows} == names, "Unexpected containers")
    for row in rows:
        name = row["Service"]
        require(row["Project"] == project, "Foreign Compose project")
        if name in JOBS or (stopped and name not in DATABASES.values()):
            require(row["State"] == "exited" and row["ExitCode"] == 0, f"{name}: unclean exit")
        else:
            require(row["State"] == "running" and row["Health"] == "healthy", f"{name}: unavailable")
    return {r["Service"]: r["ID"] for r in rows}


class Trial:
    def __init__(self, run, directory):
        self.run, self.directory = run, directory
        self.project = json.loads(run("config", "--format", "json"))["name"]
        require(re.fullmatch("bfdcheck[0-9a-f]{16}", self.project), "Expected a new disposable project")
        self.expected, self.manifest = baseline()
        self.ids = containers(run, self.project, False)
        self.instances = None
        self.keys = set()
        self.phase = "blocked"
        with self.locked() as queries:
            initial = self.read(queries)
            hashes = verify(initial, self.expected, self.manifest)
        save(directory / "initial.json", {"project": self.project, "containers": self.ids,
                                         "instances": self.instances, "hashes": hashes})
        self.phase = "running"

    def issue_key(self):
        require(self.phase == "running", "Trial closed")
        key = self.project + "-" + secrets.token_hex(16)
        self.keys.add(key)
        return key

    @contextmanager
    def locked(self):
        with ExitStack() as stack:
            queries, identities = {}, {}
            for owner, tables in self.expected.items():
                container = self.ids[DATABASES[owner]]
                queries[owner], identities[owner] = stack.enter_context(
                    trial_sql.transaction(container, owner, tables))
            require(len({v["1"] for v in identities.values()}) == 5, "Duplicate database identity")
            require(self.instances is None or identities == self.instances, "Database replaced")
            self.instances = identities
            yield queries

    def read(self, queries):
        return {owner: trial_sql.read(queries[owner], tables) for owner, tables in self.expected.items()}

    def check(self, stopped):
        require(containers(self.run, self.project, stopped) == self.ids, "Container replaced")

    def drain(self):
        require(self.phase == "running", "Drain requires a running trial")
        self.phase = "blocked"
        self.check(False)
        for wave in WAVES:
            self.run("stop", "--timeout", "30", *wave)
        self.check(True)
        self.phase = "stopped"

    def maintain(self, mode):
        require(self.phase in ("stopped", "ready"), "Drain traffic before maintenance")
        self.phase = "blocked"
        self.check(True)
        require(mode in ("restore", "refill"), "Unknown maintenance mode")
        folder = self.directory / (mode + "-" + secrets.token_hex(8))
        folder.mkdir(mode=0o700)
        with self.locked() as queries:
            before = self.read(queries)
            audit, changes = plan(before, self.expected, mode, self.keys, self.manifest["checkout"])
            digest = save(folder / "before.json", {
                "project": self.project, "instances": self.instances, "mode": mode,
                "issued": sorted(self.keys), "audit": audit, "state": before,
                "fixture": self.manifest["snapshot_sha256"],
            })
            trial_sql.apply(queries, self.expected, changes, mode)
            after = self.read(queries)
            if mode == "refill":
                for owner in ("order", "payment"):
                    require(after[owner] == before[owner], "Refill changed journals")
            hashes = verify(after, self.expected, self.manifest, references_only=mode == "refill")
            self.check(True)
            for query in queries.values():
                require(query("COMMIT; SELECT to_json(true);"), "Commit failed")

        # Cross-database commits are sequential. Verify persisted state on new sessions.
        with self.locked() as queries:
            persisted = self.read(queries)
            actual = verify(persisted, self.expected, self.manifest, references_only=mode == "refill")
            require(actual == hashes, "Persisted fixture mismatch")
            if mode == "refill":
                summary, missing = plan(persisted, self.expected, "inspect", self.keys,
                                        self.manifest["checkout"])
                require(summary == audit and not missing, "Refill failed")
        result = {"mode": mode, "export_sha256": digest, "hashes": hashes,
                  "changed": {t: len(v) for t, v in changes.items()}}
        save(folder / "complete.json", result)
        if mode == "restore":
            self.keys.clear()
        self.phase = "ready" if mode == "restore" else "stopped"
        return result

    def _claim_ready(self):
        require(self.phase == "ready", "Restore and verify before reuse or disposal")
        self.phase = "blocked"
        self.check(True)
        with self.locked() as queries:
            verify(self.read(queries), self.expected, self.manifest)

    def start(self):
        self._claim_ready()
        for wave in reversed(WAVES):
            self.run("start", "--wait", "--wait-timeout", "90", *wave)
        self.check(False)
        self.phase = "running"


@contextmanager
def isolated_trial():
    directory = ROOT / "runs" / ("trial-" + secrets.token_hex(12))
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    print("Trial evidence:", directory, flush=True)
    with service_stack("gateway", workspace=directory / "workspace") as (run, _):
        trial = Trial(run, directory)
        yield trial
        trial._claim_ready()
