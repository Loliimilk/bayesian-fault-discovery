"""Bounded delay lifecycle. Only the coordinator may supply a locked lab."""
import time

from bootstrap_kind import NAMESPACE, CheckError, require
from load_observer import _targets
import network_state as ns
import plan_delay as pd
import record_run as rr
from fault_discovery.client_capture import VerifiedSpan
from fault_discovery.client_context import CLOCK_BOUND_MS, MAX_POLL_MS, SAMPLE_MS


TTL_MS = int(pd.DURATION.removesuffix("s")) * 1000
START_LIMIT_MS = 20_000
COVER_MS = 50_000
CLEANUP_MS = 30_000


class Clock:
    def tick(self):
        return time.monotonic_ns() // 1_000_000

    def now(self):
        return time.time_ns() // 1_000_000

    def wait(self, milliseconds):
        if milliseconds > 0:
            time.sleep(milliseconds / 1000)


def summary(row):
    meta = row["metadata"]
    return {k: meta.get(k) for k in ("namespace", "name", "uid", "resourceVersion", "generation",
                                     "deletionTimestamp")}


class Session:
    def __init__(self, api, journal, plan, command, expected, clock):
        self.api, self.journal, self.clock = api, journal, clock
        self.plan, self.command, self.expected = plan, command, expected
        self.requests = {r["metadata"]["name"]: r for r in plan["resources"]}
        self.owners = {t["name"]: t["uid"] for t in expected.values()}
        self.created = {}
        self.pending = None
        self.started = None
        self.previous = None
        self.joint = None
        self.observed_rules = {}
        self.recording_failed = False
        self.interrupted = False
        self.witness = None

    def record(self, event, **data):
        self.journal.write(dict(event=event, utc_ms=self.clock.now(), tick_ms=self.clock.tick(), **data))

    def cleanup_record(self, event, **data):
        # A broken evidence volume must never suppress a delete attempt.
        try:
            self.record(event, **data)
        except (Exception, KeyboardInterrupt):
            self.recording_failed = True

    def mine(self, row):
        name = row["metadata"]["name"]
        return name in self.created and ns.owned(row, self.requests[name], self.created[name]["uid"])

    def sample(self):
        tick, start = self.clock.tick(), self.clock.now()
        node = self.api.node_ms()
        local = self.clock.now()
        if self.witness is None:
            pods, generator_uid = self.api.pods(), None
        else:
            pods, generator_uid = self.witness()
        version, rows = self.api.networks()
        pod_version, states = self.api.states()
        end = self.clock.now()
        bound = max(abs(node - start), abs(node - local))
        previous = self.previous
        gap = None if previous is None else tick - previous[0]
        self.record("sample", generator_uid=generator_uid, before_ms=start, after_ms=end, monotonic_ms=tick, gap_ms=gap,
                    node_time_ms=node, local_time_ms=local, clock_bound_ms=bound,
                    network_version=version, pod_network_version=pod_version,
                    owned=[r for r in rows if self.mine(r)], foreign=[summary(r) for r in rows if not self.mine(r)],
                    pod_network=states, pods=[summary(p) for p in pods])
        require(start <= local <= end and end - start <= MAX_POLL_MS and bound <= CLOCK_BOUND_MS
                and abs(end - start - (self.clock.tick() - tick)) <= 5, "Unbounded network observation")
        require(self.clock.tick() - self.started < TTL_MS, "Delay TTL elapsed")
        if previous is not None:
            require(previous[2] <= start and 0 < gap <= SAMPLE_MS + MAX_POLL_MS
                    and end - previous[1] <= SAMPLE_MS + MAX_POLL_MS
                    and abs(start - self.origin[1] - (tick - self.origin[0])) <= 5, "Network observation gap")
        else:
            self.origin = (tick, start)
        self.previous = tick, start, end

        _targets(pods, self.expected)
        pd.verify_plan(self.plan, self.plan["run_id"], self.command, self.plan["namespace_uid"],
                       self.expected, pods)
        by_name = {r["metadata"]["name"]: r for r in rows}
        require(len(rows) == len(by_name) and by_name.keys() == self.created.keys()
                and all(self.mine(r) for r in rows), "Missing, foreign or replaced network resource")
        per_pod = {ns.owner(s, self.owners): s for s in states}
        require(len(per_pod) == len(states), "Duplicate per-pod state")
        active = {}
        for name, row in by_name.items():
            meta = row["metadata"]
            request = self.requests[name]
            require(not meta.get("deletionTimestamp") and meta["generation"] == self.created[name]["generation"]
                    and row["spec"] == request["spec"], "Delay changed or terminating")
            target = request["spec"]["selector"]["fieldSelectors"]["metadata.name"]
            state = per_pod.pop(target, None)
            if state is not None:
                require(not state.get("status", {}).get("failedMessage"), "Traffic rule failed")
                if state["spec"].get("tcs"):
                    identity = (state["metadata"]["uid"], state["metadata"]["generation"])
                    require(self.observed_rules.setdefault(target, identity) == identity, "Traffic rule replaced")
            if ns.injected(row, request, state):
                active[name] = [state["metadata"]["uid"], state["metadata"]["generation"]]
        require(all(ns.empty(s) for s in per_pod.values()), "Unrelated traffic rules")
        return active, end + bound, start - bound

    def observe(self):
        self.previous = None
        first = None
        while True:
            active, latest, earliest = self.sample()
            if first is None:
                require(self.clock.tick() - self.started <= START_LIMIT_MS, "Joint injection timeout")
                if active.keys() == self.requests.keys():
                    self.joint, first = active, latest
                    self.record("joint", first_ms=first, instances=active)
            else:
                require(active == self.joint, "Joint exposure lost")
                if earliest >= first + COVER_MS:
                    self.record("covered", first_ms=first, through_ms=earliest)
                    return VerifiedSpan(first, earliest, True)
            self.clock.wait(self.previous[0] + (SAMPLE_MS if first is not None else 1000) - self.clock.tick())

    def cleared(self, states):
        remaining = {ns.owner(s, self.owners): s for s in states}
        if len(remaining) != len(states) or not all(ns.empty(s) for s in states):
            return False
        for target, (uid, generation) in self.observed_rules.items():
            state = remaining.get(target)
            if not state or state["metadata"]["uid"] != uid or state["metadata"]["generation"] <= generation:
                return False
        return True

    def cleanup(self, emergency):
        deadline = self.clock.tick() + CLEANUP_MS
        self.cleanup_record("cleanup", emergency=emergency, pending=self.pending, created=self.created)
        while self.clock.tick() < deadline:
            try:
                version, rows = self.api.networks()
                ours = [r for r in rows if self.mine(r)]
                self.cleanup_record("inventory", version=version, owned=[summary(r) for r in ours],
                                    foreign=[summary(r) for r in rows if not self.mine(r)])
                for row in ours:
                    if row["metadata"].get("deletionTimestamp"):
                        continue
                    try:
                        self.cleanup_record("delete", resource=summary(row))
                        self.api.delete(row)
                        self.cleanup_record("accepted", resource=summary(row))
                    except (Exception, KeyboardInterrupt) as error:
                        self.interrupted |= isinstance(error, KeyboardInterrupt)
                        self.cleanup_record("delete-error", error=type(error).__name__)
                if not rows:
                    version, states = self.api.states()
                    self.cleanup_record("rules", version=version, pod_network=states)
                    if self.cleared(states):
                        self.api.verify_idle()
                        if self.pending is not None or self.recording_failed or self.clock.tick() >= deadline:
                            break
                        self.record("removed", elapsed_ms=self.clock.tick() - self.started,
                                    ttl_elapsed=self.clock.tick() - self.started >= TTL_MS)
                        return
                if not ours and (rows or self.pending is not None):
                    break
            except (Exception, KeyboardInterrupt) as error:
                self.interrupted |= isinstance(error, KeyboardInterrupt)
                self.cleanup_record("recheck-error", error=type(error).__name__)
            try:
                self.clock.wait(1000)
            except KeyboardInterrupt:
                self.interrupted = True
                self.cleanup_record("interrupted-cleanup")
        self.cleanup_record("blocked")
        raise CheckError("Cleanup unconfirmed. Stop the series and inspect the journal")

    def run(self):
        require(self.started is None and self.requests, "Expected one unused nonzero delay session")
        self.record("plan", plan=self.plan, targets=self.expected, ttl_ms=TTL_MS)
        self.started = self.clock.tick()
        completed = False
        try:
            for name, request in self.requests.items():
                self.api.guard()
                self.previous = None
                self.sample()
                require(self.clock.tick() - self.started < START_LIMIT_MS, "Delay creation timeout")
                self.record("intent", name=name)
                self.pending = name
                row = self.api.create(request)
                meta = row["metadata"]
                require(ns.owned(row, request, meta["uid"]) and meta["name"] == name, "Unconfirmed creation")
                self.created[name] = {"uid": meta["uid"], "generation": meta["generation"]}
                self.pending = None
                self.record("created", resource=summary(row))
                require(row["spec"] == request["spec"], "Admission changed the delay")
            span = self.observe()
            completed = True
        except BaseException as error:
            self.cleanup_record("aborted", error=type(error).__name__)
            raise
        finally:
            self.cleanup(not completed)
        if self.interrupted:
            raise KeyboardInterrupt
        self.journal.seal()
        return span
