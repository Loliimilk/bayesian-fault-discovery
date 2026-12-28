"""Controlled clocks and synthetic Kubernetes responses. No lab is contacted."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from test_plan_delay import fixture, RUN, UID, PAIR, SPACE, HEAD
import delay_session as ds
import kind_delay as kd
import network_state as ns
import plan_delay as pd
from bootstrap_kind import CheckError


class FakeClock:
    ms = 0

    def now(self):
        return 1_800_000_000_000 + self.ms

    def tick(self):
        return self.ms

    def wait(self, ms):
        self.ms += max(ms, 0)


class Archive:
    def __init__(self):
        self.events = []
        self.sealed = False

    def write(self, entry):
        self.events.append(deepcopy(entry))

    def seal(self):
        self.sealed = True


class Lab:
    def __init__(self):
        self.clock = FakeClock()
        self.expected, self.store = fixture()
        for name, pod in zip(SPACE.target_order, self.store):
            runtime = {"name": "postgres" if name.endswith("-db") else name, "ready": True,
                       "containerID": "runtime-" + name, "imageID": "image-" + name, "restartCount": 0}
            pod["status"]["containerStatuses"] = [runtime]
            self.expected[name].update(image=name, image_id=runtime["imageID"],
                                       container_id=runtime["containerID"], restarts=0)
        self.rows, self.rules, self.deleted = [], {}, []
        self.on_read = lambda: None

    def guard(self):
        pass

    def node_ms(self):
        return self.clock.now()

    def pods(self):
        return deepcopy(self.store)

    def networks(self):
        self.on_read()
        return "123", deepcopy(self.rows)

    def states(self):
        return "456", deepcopy(list(self.rules.values()))

    def create(self, request):
        row = deepcopy(request)
        meta = row["metadata"]
        meta.update(uid="uid-" + meta["name"], generation=1, resourceVersion="7")
        target = row["spec"]["selector"]["fieldSelectors"]["metadata.name"]
        key = "bfd-store/" + target
        record = {"id": key, "phase": "Injected", "injectedCount": 1, "recoveredCount": 0, "selectorKey": "."}
        row["status"] = {"experiment": {"desiredPhase": "Run", "containerRecords": [record]},
                         "conditions": [{"type": k, "status": v} for k, v in
                                        [("AllInjected", "True"), ("Selected", "True"),
                                         ("Paused", "False"), ("AllRecovered", "False")]],
                         "instances": {key: 1}}
        self.rows.append(row)
        ref = {"name": target, "kind": "Pod", "uid": meta["annotations"]["expected-pod-uid"]}
        rule = {"type": "netem", "source": "bfd-store/" + meta["name"], "delay": row["spec"]["delay"]}
        self.rules[target] = {"metadata": {"name": target, "uid": "state-" + target, "namespace": "bfd-store",
                                          "generation": 1, "ownerReferences": [ref]},
                              "spec": {"tcs": [rule]}, "status": {"observedGeneration": 1}}
        return deepcopy(row)

    def delete(self, row):
        self.deleted.append(row["metadata"]["uid"])
        self.rows.remove(row)
        state = self.rules[row["spec"]["selector"]["fieldSelectors"]["metadata.name"]]
        state["spec"] = {}
        state["metadata"]["generation"] = 2
        state["status"]["observedGeneration"] = 2

    def verify_idle(self):
        if self.rows or not all(ns.empty(s) for s in self.rules.values()):
            raise CheckError("not idle")


def session(lab, archive, command=PAIR):
    plan = pd.build_plan(RUN, command, UID, lab.expected, lab.store)
    return ds.Session(lab, archive, plan, command, lab.expected, lab.clock)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.lab, self.archive = Lab(), Archive()
        self.session = session(self.lab, self.archive)

    def events(self, name):
        return [r for r in self.archive.events if r["event"] == name]

    def test_joint_window_and_confirmed_removal(self):
        span = self.session.run()
        self.assertTrue(span.fault and self.archive.sealed)
        self.assertEqual(span.through_ms - span.first_ms, 50_000)
        self.assertEqual(len(self.events("joint")), 1)
        self.assertEqual(len(self.events("created")), 2)
        self.assertEqual(len(self.events("accepted")), 2)
        self.assertFalse(self.events("cleanup")[0]["emergency"])
        self.assertFalse(self.events("removed")[0]["ttl_elapsed"])
        self.assertEqual(len(self.events("rules")[0]["pod_network"]), 2)
        self.assertEqual(self.events("sample")[-1]["gap_ms"], 5000)
        self.assertEqual(len(self.events("sample")[-1]["owned"]), 2)

    def test_single_delay_and_control_boundary(self):
        with self.assertRaises(CheckError):
            session(self.lab, self.archive, SPACE.control).run()
        session(self.lab, self.archive, next(SPACE.commands())).run()
        self.assertEqual(len(self.lab.deleted), 1)

    def test_partial_then_joint_does_not_backdate_start(self):
        def partial():
            if len(self.lab.rows) == 2:
                self.lab.rows[1]["status"]["conditions"][0]["status"] = "True" if self.lab.clock.ms >= 3000 else "False"
        self.lab.on_read = partial
        self.assertEqual(self.session.run().first_ms, 1_800_000_003_000)

    def test_disjoint_confirmations_never_make_a_window(self):
        def alternate():
            if len(self.lab.rows) == 2:
                for i, row in enumerate(self.lab.rows):
                    row["status"]["conditions"][0]["status"] = str(i == self.lab.clock.ms // 1000 % 2)
        self.lab.on_read = alternate
        with self.assertRaisesRegex(CheckError, "Joint injection timeout"):
            self.session.run()
        self.assertFalse(self.events("joint"))
        self.assertEqual(len(self.lab.deleted), 2)
        self.assertTrue(self.events("cleanup")[0]["emergency"])

    def test_second_create_reply_lost_never_adopts_unknown_uid(self):
        create = self.lab.create

        def lost(request):
            result = create(request)
            if len(self.lab.rows) == 2:
                raise TimeoutError
            return result
        self.lab.create = lost
        with self.assertRaisesRegex(CheckError, "Cleanup unconfirmed"):
            self.session.run()
        self.assertEqual(len(self.lab.deleted), 1)
        self.assertEqual(len(self.lab.rows), 1)
        self.assertTrue(self.events("inventory")[-1]["foreign"])
        self.assertFalse(self.archive.sealed)

    def test_second_create_error_still_removes_first(self):
        create = self.lab.create

        def reject(request):
            if self.lab.rows:
                raise OSError
            return create(request)
        self.lab.create = reject
        with self.assertRaises(CheckError):
            self.session.run()
        self.assertEqual(len(self.lab.deleted), 1)
        self.assertFalse(self.lab.rows)
        self.assertTrue(self.events("blocked"))

    def test_replacement_restart_or_lost_joint_status(self):
        for mutate in (lambda lab: lab.store[5]["metadata"].update(uid=RUN),
                       lambda lab: lab.store[5]["status"]["containerStatuses"][0].update(restartCount=1),
                       lambda lab: lab.rows[0]["status"]["experiment"].update(desiredPhase="Stop"),
                       lambda lab: lab.rows[0]["status"]["experiment"]["containerRecords"][0].update(id="other"),
                       lambda lab: lab.rows[0]["status"]["conditions"].append({"type": "Paused", "status": "True"}),
                       lambda lab: lab.rules["payment-rs-pod"]["status"].update(observedGeneration=0),
                       lambda lab: lab.rules["payment-rs-pod"]["spec"]["tcs"][0].update(source="foreign"),
                       lambda lab: lab.rules["payment-rs-pod"]["metadata"].update(uid="replacement")):
            lab, archive = Lab(), Archive()

            def change():
                if lab.clock.ms >= 5000 and lab.rows:
                    lab.on_read = lambda: None
                    mutate(lab)
            lab.on_read = change
            with self.subTest(change=mutate), self.assertRaises(CheckError):
                session(lab, archive).run()
            self.assertEqual(len(lab.deleted), 2)
            self.assertFalse(archive.sealed)

    def test_gap_clock_jump_or_expired_ttl(self):
        for jump in (9500, 100000):
            lab, archive = Lab(), Archive()
            lab.clock.wait = lambda ms: setattr(lab.clock, "ms", lab.clock.ms + (jump if not lab.clock.ms else ms))
            with self.assertRaisesRegex(CheckError, "TTL" if jump == 100000 else "gap"):
                session(lab, archive).run()
            self.assertEqual(len(lab.deleted), 2)
            self.assertFalse(archive.sealed)
        self.lab.node_ms = lambda: self.lab.clock.now() + 5001
        with self.assertRaisesRegex(CheckError, "Unbounded"):
            self.session.run()
        self.assertFalse(self.lab.deleted)

    def test_keyboard_interrupt_cleans_up_and_propagates(self):
        def interrupt():
            if len(self.lab.rows) == 2:
                self.lab.on_read = lambda: None
                raise KeyboardInterrupt
        self.lab.on_read = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.session.run()
        self.assertEqual(len(self.lab.deleted), 2)
        self.assertTrue(self.events("removed"))
        self.assertFalse(self.archive.sealed)

    def test_interrupt_during_cleanup_retries_but_never_returns_a_span(self):
        delete = self.lab.delete

        def interrupt(row):
            self.lab.delete = delete
            raise KeyboardInterrupt
        self.lab.delete = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.session.run()
        self.assertEqual(len(self.lab.deleted), 2)
        self.assertTrue(self.events("removed"))
        self.assertFalse(self.archive.sealed)

    def test_accepted_delete_is_not_proof_of_removal(self):
        def terminating(row):
            for live in self.lab.rows:
                if live["metadata"]["uid"] == row["metadata"]["uid"]:
                    live["metadata"]["deletionTimestamp"] = "pending"
        self.lab.delete = terminating
        with self.assertRaisesRegex(CheckError, "Cleanup unconfirmed"):
            self.session.run()
        self.assertEqual(len(self.events("accepted")), 2)
        self.assertFalse(self.events("removed"))
        self.assertFalse(self.archive.sealed)

    def test_failed_journal_never_prevents_cleanup(self):
        write = self.archive.write

        def fail(row):
            if row["event"] == "created" or self.lab.deleted:
                raise OSError
            write(row)
        self.archive.write = fail
        with self.assertRaises(CheckError):
            self.session.run()
        self.assertEqual(len(self.lab.deleted), 1)
        self.assertFalse(self.archive.sealed)

    def test_same_name_foreign_uid_is_never_deleted(self):
        def replace():
            if len(self.lab.rows) == 2:
                self.lab.rows[0]["metadata"]["uid"] = "other"
        self.lab.on_read = replace
        with self.assertRaises(CheckError):
            self.session.run()
        self.assertEqual(len(self.lab.deleted), 1)
        self.assertNotIn("other", self.lab.deleted)
        self.assertTrue(self.events("blocked"))

    def test_conflict_reloads_resource_version_before_retry(self):
        delete = self.lab.delete

        def conflict(row):
            if row["metadata"]["resourceVersion"] == "7":
                self.lab.rows[0]["metadata"]["resourceVersion"] = "8"
                self.lab.delete = delete
                raise CheckError("conflict")
        self.lab.delete = conflict
        self.session.run()
        self.assertEqual(len(self.lab.deleted), 2)
        self.assertEqual(self.events("delete")[-1]["resource"]["resourceVersion"], "8")

    def test_controller_loss_or_unacknowledged_rule_removal_blocks_series(self):
        for problem in ("controller", "rules", "missing"):
            lab, archive = Lab(), Archive()
            delete = lab.delete

            def remove(row):
                delete(row)
                if problem == "rules":
                    lab.rules["payment-rs-pod"]["status"]["observedGeneration"] = 1
                elif problem == "missing" and not lab.rows:
                    lab.rules.clear()
            lab.delete = remove
            if problem == "controller":
                lab.verify_idle = Mock(side_effect=CheckError("no controller"))
            with self.assertRaisesRegex(CheckError, "Cleanup unconfirmed"):
                session(lab, archive).run()
            self.assertFalse(archive.sealed)
            self.assertFalse(lab.rows)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.store = Mock(uid=UID)
        self.store.lab.kubectl = ["kubectl", "--kubeconfig", "fixture"]
        self.store.lab.run.return_value = UID
        self.api = kd.KindNetwork(self.store, {})
        self.plan = pd.build_plan(RUN, PAIR, UID, self.lab.expected, self.lab.store)
        self.row = self.lab.create(self.plan["resources"][0])

    def test_only_exact_uid_and_version_can_be_deleted(self):
        with patch.object(kd.subprocess, "run", return_value=Mock(returncode=0)) as run:
            self.api.delete(self.row)
            args = run.call_args.args[0]
            self.assertEqual(args[-5:-3], ["delete", "--raw"])
            self.assertEqual(args[-3], "/apis/chaos-mesh.org/v1alpha1/namespaces/bfd-store/networkchaos/"
                             + self.row["metadata"]["name"])
            self.assertEqual(json.loads(run.call_args.kwargs["input"])["preconditions"],
                             {"uid": self.row["metadata"]["uid"], "resourceVersion": "7"})
            self.store.lab.run.return_value = "other"
            with self.assertRaises(CheckError):
                self.api.delete(self.row)
            run.assert_called_once()

    def test_paginated_or_wrong_kind_list_is_not_joint_evidence(self):
        payload = {"kind": "NetworkChaosList", "metadata": {"resourceVersion": "11"}, "items": [self.row]}
        self.store.lab.kube.return_value = json.dumps(payload)
        self.assertEqual(self.api.networks(), ("11", [self.row]))
        self.store.lab.kube.assert_called_once_with("get", "--raw", "/apis/chaos-mesh.org/v1alpha1/networkchaos")
        with self.assertRaises(CheckError):
            self.api.states()
        payload["metadata"]["continue"] = "page"
        self.store.lab.kube.return_value = json.dumps(payload)
        with self.assertRaises(CheckError):
            self.api.networks()

    def test_empty_pod_object_must_be_current_acknowledged_and_owned(self):
        lab = self.store.lab
        lab.namespace.return_value = UID
        lab.kube.return_value = json.dumps({"items": self.lab.store})
        state = self.lab.rules["payment-rs-pod"]
        with self.assertRaises(CheckError):
            ns.idle_network(lab, [state])
        self.lab.delete(self.row)
        ns.idle_network(lab, [state])
        for obj, change in ((state["status"], {"observedGeneration": 1}),
                            (state["status"], {"failedMessage": "error"}),
                            (state["metadata"]["ownerReferences"][0], {"uid": RUN}),
                            (state["metadata"], {"namespace": "other"}),
                            (state["spec"], {"iptables": [{"source": "other"}]})):
            with patch.dict(obj, change), self.assertRaises(CheckError):
                ns.idle_network(lab, [state])

    def test_journal_survives_reopen_and_blocks_uncertain_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = kd.Journal(root, RUN)
            session(Lab(), journal).run()
            entries = [json.loads(p.read_bytes()) for p in sorted(journal.directory.glob("[0-9]*.json"))]
            self.assertEqual((entries[0]["event"], entries[-1]["event"]), ("plan", "removed"))
            self.assertEqual(len([r for r in entries if r["event"] == "created"]), 2)
            with self.assertRaises(FileExistsError):
                kd.Journal(root, RUN)
            kd.Journal(root, UID).write({"event": "intent"})
            with self.assertRaisesRegex(CheckError, "Unresolved"):
                kd.Journal(root, "d8676925-c5ac-4554-9f7d-98e97a518a79")

    def test_arm_requires_matching_preview_lock_and_one_use(self):
        manifest = {"source": {"commit": "f" * 40}, "delays_ms": list(PAIR.delays_ms)}
        receipt = {"passed": True, "stage_sha256": HEAD}
        digest = kd.rr.digest(self.plan)
        adapter = Lab()
        self.store.snapshot.return_value = self.lab.expected
        with (patch.object(kd, "locked_lab") as lock,
              patch.object(kd.rr, "verify", return_value=(manifest, receipt, HEAD)),
              patch.object(kd.rr, "source", return_value=manifest["source"]),
              patch.object(kd.chaos, "verify_release", return_value={"store_namespace_uid": UID, "pods": {}}),
              patch.object(kd.pd, "namespace_opt_in") as opt,
              patch.object(kd, "Store", return_value=self.store),
              patch.object(kd, "KindNetwork", return_value=adapter),
              patch.object(kd, "Clock", return_value=adapter.clock),
              patch.object(kd, "Journal", side_effect=lambda *args: Archive()) as journal):
            with self.assertRaises(CheckError), kd.admitted("default", RUN, HEAD, digest, opt_in="other"):
                self.fail()
            lock.assert_not_called()
            with self.assertRaises(CheckError), kd.admitted("default", RUN, HEAD, "wrong", opt_in="bfd-store"):
                self.fail()
            journal.assert_not_called()
            with kd.admitted("default", RUN, HEAD, digest, opt_in="bfd-store") as execute:
                self.assertTrue(execute().fault)
                with self.assertRaises(CheckError):
                    execute()
            lock.assert_called_with("default", check_resources=True, existing_only=True)
            opt.assert_called_with(lock.return_value.__enter__.return_value, UID)
            with kd.admitted("default", RUN, HEAD, digest, opt_in="bfd-store") as expired:
                pass
            with self.assertRaises(CheckError):
                expired()
