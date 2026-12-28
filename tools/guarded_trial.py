"""Coordinate one explicitly authorized trial. No automatic retries or search loop."""
import argparse
import json
import time
from uuid import UUID

from bootstrap_kind import NAMESPACE, locked_lab, require
import check_readiness as cr
from cooldown import FRESH, RECHECK
from delay_session import COVER_MS
import kind_cooldown as cooldown
import kind_delay
import kind_load
from kind_store import Store
import load_evidence
import load_export
import load_observer
import record_run as rr
import trial_exposure


# This runs inside the existing read-only reader, never inside k6. Ignore
# incomplete lines while the generator appends to the file.
PREFIX = """import os, stat, sys
try:
    fd = os.open('/capture/' + sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
except FileNotFoundError:
    sys.exit(0)
with os.fdopen(fd, 'rb') as f:
    if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
        raise ValueError('unexpected capture type')
    sys.stdout.buffer.write(f.read(65536))
"""


def read_start(raw, plan, uid):
    """One witnessed start spends budget even if the other stream never arrives."""
    setup = None
    for line in raw.split(b"\n")[:-1]:
        event = json.loads(line)
        require(event["run_id"] == plan["run_id"] and event["capture_id"] == uid, "Foreign event")
        if setup is None:
            require(event["type"] == "setup" and event["manifest_sha256"] == plan["manifest_sha256"]
                    and type(event["ms"]) is int and event["ms"] > 0, "Invalid k6 setup")
            setup = event["ms"]
            continue
        stream, = [s for s in plan["streams"] if s["id"] == event["operation"]]
        limit = stream["starts_per_second"] * stream["duration_s"]
        require(event["type"] == "start"
                and event["setup_ms"] == setup and type(event["ms"]) is int and event["ms"] >= setup
                and type(event["iteration"]) is int and 0 <= event["iteration"] < limit, "Invalid first start")
        return line.decode()
    return None


def write(folder, name, data):
    raw = rr.encode(data)
    path = rr.safe_path(folder, name + ".json")
    rr.publish(path, raw)
    require(path.read_bytes() == raw, "Trial evidence readback failed")


def receipts(directory, docs):
    return {d["kind"]: json.loads(rr.safe_path(directory, d["kind"] + ".json").read_bytes())["uid"]
            for d in docs}


def check_previous():
    root = rr.safe_path(rr.ROOT, "runs/attempts")
    if not root.exists():
        return
    for previous in root.iterdir():
        require(previous.is_dir() and not previous.is_symlink(), "Unexpected attempt directory")
        final = rr.safe_path(previous, "result.json")
        require(final.is_file() and not (previous / "blocked.json").exists(), "Unresolved trial. Stop for review")
        result = json.loads(final.read_bytes())
        require(result["run_id"] == previous.name and result["recovered"] is True
                and result["start"] == "confirmed" and result["review_required"] is False,
                "Previous trial requires review")


def open_attempt(plan, head, preview):
    folder = rr.safe_path(rr.ROOT, "runs/attempts/" + plan["run_id"])
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    write(folder, "plan", {"manifest": plan, "readiness_sha256": head, "plan_sha256": preview})
    return folder


class Watch:
    def __init__(self, store, plan, head, docs, before, session, folder):
        self.store, self.plan, self.head, self.docs = store, plan, head, docs
        self.before, self.session, self.folder = before, session, folder
        self.submitting = False
        self.started = self.proof = self.reader_uid = None

    def status(self):
        state = "confirmed" if self.started else "unknown" if self.submitting else "not_submitted"
        debit = int(bool(self.started)) if state != "unknown" else None
        return dict(run_id=self.plan["run_id"], start=state, budget_units=debit if self.session else 0)

    def before_job(self, directory):
        self.directory = directory
        uids = receipts(directory, self.docs[:-1])
        self.reader_uid = load_export.start_reader(self.store.lab, self.plan, uids, directory)
        # Creating the reader can take time. Revalidate before issuing the Job.
        current = cr.verify_store(self.store)
        cr.compare(self.before, current)
        checked = time.monotonic()
        rr.verify(self.plan["run_id"], self.head)
        self.store.guard()
        if self.session:
            self.session.api.guard()
        counters = cooldown.probe(self.store, current["targets"])
        with cooldown.forward(self.store.lab, cooldown.MONITOR, "pod/" + cooldown.NAME, 9090) as binding:
            sample = cooldown.sample(self.store, current, counters, binding)
            require(max(sample["ages_ms"].values()) <= FRESH, "Stale prelaunch metrics")
            write(self.folder, "prelaunch", sample)
        write(self.folder, "submission", dict(run_id=self.plan["run_id"], utc=rr.utc(), reader=self.reader_uid))
        require((time.monotonic() - checked) * 1000 <= RECHECK, "Prelaunch admission expired")
        self.submitting = True

    def confirm(self, generator):
        uid = generator["uid"]
        require(str(UUID(uid)) == uid and UUID(uid).version == 4, "Invalid generator UID")
        ns = self.docs[0]["metadata"]["name"]
        raw = load_export._kubectl(self.store.lab, ["exec", "-n", ns, "capture-reader", "-c", "reader",
                                                  "--", "python", "-I", "-B", "-c", PREFIX, uid + ".events.jsonl"])
        self.started = read_start(raw, self.plan, uid)
        if self.started:
            write(self.folder, "started", dict(self.status(), generator=generator, event=self.started))
        return self.started

    def expose(self, generator):
        require(self.started and self.session is not None, "No confirmed nonzero trial")
        ns = self.docs[0]["metadata"]["name"]

        def witness():
            cr.check_chaos_resources(self.store.lab, observing_network=True)
            pods = json.loads(self.store.lab.kube("get", "pods", "-A", "-o", "json"))["items"]
            own = load_observer.candidates(pods, ns, self.reader_uid)
            require(len(own) == 1 and own[0]["status"]["phase"] == "Running"
                    and load_observer._generator(own[0], self.docs[-1], generator["job_uid"]) == generator,
                    "Lost or replaced load generator")
            return [p for p in pods if p["metadata"]["namespace"] == NAMESPACE], generator["uid"]

        rr.verify(self.plan["run_id"], self.head)
        end = json.loads(self.started)["setup_ms"] + min(s["duration_s"] for s in self.plan["streams"]) * 1000
        require(self.session.api.node_ms() + COVER_MS <= end, "Too late for a complete exposure")
        self.session.witness = witness
        # Session.run owns the finally block, including failures in witness or journal writes.
        span = self.session.run()
        self.proof, samples = trial_exposure.read(self.plan, self.before["targets"], generator["uid"],
                                                 self.store.uid, self.head)
        require(self.proof["first_ms"] == span.first_ms and self.proof["through_ms"] == span.through_ms,
                "Exposure replay mismatch")
        for i, sample in enumerate(samples):
            write(self.directory, f"sample-{i:03d}", sample)
        return samples


def coordinate(store, plan, head, docs, before, session, folder):
    watch = Watch(store, plan, head, docs, before, session, folder)
    try:
        directory = kind_load.create(store.lab, store.uid, before, plan, head, docs, before_job=watch.before_job)
        write(folder, "job", {"job_uid": receipts(directory, docs)["Job"], "utc": rr.utc()})
        result = load_evidence.collect(store, before, plan, head, docs, directory, watch=watch)
        require(watch.started and (not session or watch.proof), "Incomplete load or exposure")
        write(folder, "archive", result)
        digest = result["archive_sha256"]
        score = result["score"]
        def finish():
            write(folder, "recovery", dict(run_id=plan["run_id"], archive_sha256=digest, utc=rr.utc()))
            return True

        # Consume the final check here. Another invocation always needs fresh admission.
        recovered = cooldown.recover_under_lock(store, plan["run_id"], head, digest,
                                               confirm="restore-issued-checkouts", launch=finish)
        require(recovered is True and (folder / "recovery.json").is_file(), "Recovery not confirmed")
        command = kind_delay.pd.DelayCommand(kind_delay.pd.store_space(), tuple(plan["delays_ms"]))
        passed = score["control_client_pass"] if not session else None
        review = score["D"] is None or passed is False or bool(result["telemetry_problems"])
        final = dict(watch.status(), archive_sha256=digest, recovered=True, review_required=review,
                     command_id=command.command_id, C=command.cost,
                     K=score["K"], D=score["D"], control_pass=passed, utc=rr.utc())
        write(folder, "result", final)
        return final
    except BaseException as error:
        # Submission without a durable first event is unresolved even after process loss.
        try:
            write(folder, "blocked", dict(watch.status(), error=type(error).__name__, utc=rr.utc()))
        except OSError:
            pass
        raise


def run(context, run_id, head, *, plan_sha256=None, opt_in, confirm):
    """Run only on the dedicated lab, using an independently reviewed preview for faults."""
    require(opt_in == NAMESPACE and confirm == "create-and-restore-test-orders", "Explicit trial opt-in required")
    with locked_lab(context, check_resources=True, existing_only=True) as lab:
        return run_under_lock(lab, run_id, head, plan_sha256=plan_sha256, opt_in=opt_in, confirm=confirm)


def run_under_lock(lab, run_id, head, *, plan_sha256, opt_in, confirm):
    """Use the caller's exclusive lab lock for the entire operation."""
    require(opt_in == NAMESPACE and confirm == "create-and-restore-test-orders", "Explicit trial opt-in required")
    check_previous()
    plan, receipt, verified = rr.verify(run_id, head)
    require(receipt and receipt["passed"] is True and head == verified == receipt["stage_sha256"]
            and rr.source() == plan["source"], "Invalid trial admission")
    script = rr.safe_path(rr.directory(run_id), "inputs/" + plan["generator"]["script"]).read_bytes()
    docs = kind_load._documents(plan, script)
    require(not rr.safe_path(rr.ROOT, "runs/load/" + run_id).exists(), "Existing load attempt")
    if any(plan["delays_ms"]):
        require(plan_sha256, "Review the delay preview first")
        store, session = kind_delay.prepare(lab, run_id, plan, head, plan_sha256)
    else:
        require(plan_sha256 is None, "Unexpected delay preview for a control")
        store = Store(lab, lab.run("status"), plan["source"]["commit"], None)
        session = None
    before = cr.verify_store(store)
    require(not session or before["targets"] == session.expected, "Changed delay targets")
    folder = open_attempt(plan, head, plan_sha256)
    return coordinate(store, plan, head, docs, before, session, folder)


def replay(run_id, head, archive_sha256):
    """Recompute the archived client result without submitting a Job or opening the lab."""
    plan, receipt, verified = rr.verify(run_id, head)
    require(receipt and receipt["passed"] is True and head == verified, "Invalid admission digest")
    script = rr.safe_path(rr.directory(run_id), "inputs/" + plan["generator"]["script"]).read_bytes()
    directory = rr.safe_path(rr.ROOT, "runs/load/" + run_id)
    return load_evidence.verify(directory, plan, head, kind_load._documents(plan, script), archive_sha256)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay a guarded trial offline.", allow_abbrev=False)
    parser.add_argument("run_id")
    parser.add_argument("--readiness", required=True)
    parser.add_argument("--archive", required=True)
    args = parser.parse_args()
    print(json.dumps(replay(args.run_id, args.readiness, args.archive), indent=2))
