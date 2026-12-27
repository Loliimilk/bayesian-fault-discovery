"""Verify the frozen trial format and interrupted writes without running a workload."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import record_run as rr
from kind_postgres import IMAGE as POSTGRES
from prometheus_config import IMAGE as PROMETHEUS
from toolchain import pins
from trial_store import baseline


REVISION = {"commit": "a" * 40, "tree": "b" * 40, "dirty": False}
CONTROL = [0] * 11


class ContractTests(unittest.TestCase):
    def test_contract_matches_reviewed_inputs(self):
        data = dict(rr.inputs(ROOT))
        self.assertEqual(len(data), 14)
        registry = json.loads(data["contracts/targets.json"])
        self.assertEqual(rr.FIXED["profile"], registry["profile"])
        self.assertEqual(rr.FIXED["target_order"], [r["name"] for r in registry["targets"]])
        graph = rr.FIXED["graph"]
        self.assertEqual(graph["source"], "reference")
        self.assertEqual(graph["sha256"], rr.INPUTS[graph["path"]])
        self.assertEqual(set(json.loads(data[graph["path"]])), {"browse", "checkout"})
        _, snapshot = baseline()
        self.assertEqual(rr.FIXED["snapshot_sha256"], snapshot["snapshot_sha256"])
        routes = json.loads(data["contracts/http.json"])["routes"]
        self.assertEqual([s["id"] for s in rr.FIXED["streams"]], ["browse", "checkout"])
        for stream in rr.FIXED["streams"]:
            route = routes[stream["id"]]
            for key in ("method", "path", "status"):
                self.assertEqual(stream[key], route[key])
            self.assertEqual(stream["body"], route.get("request"))
            self.assertEqual(stream["sha256"], rr.digest({k: v for k, v in stream.items() if k != "sha256"}))
            self.assertEqual(stream["starts_per_second"] * stream["duration_s"], 720)
        self.assertEqual(rr.FIXED["streams"][1]["body"], snapshot["checkout"])

    def test_versions_are_pins(self):
        actual = rr.FIXED["configured"]
        for key, value in pins().items():
            if key.endswith("_VERSION"):
                self.assertEqual(actual[key.removesuffix("_VERSION").lower()], value)
        self.assertEqual(actual["node_image"], pins()["KIND_NODE_IMAGE"])
        self.assertEqual(actual["base_image"], (ROOT / "apps/store/Dockerfile.service").read_text().split()[1])
        self.assertEqual(actual["postgres_image"], POSTGRES)
        self.assertEqual(actual["prometheus_image"], PROMETHEUS)

    def test_dirty_and_untracked_sources_fail_closed(self):
        ids = (REVISION["commit"] + "\n" + REVISION["tree"]).encode()
        tracked = "\n".join([rr.SCHEMA, *rr.INPUTS]).encode()
        with patch.object(rr.subprocess, "check_output", side_effect=[b" M file"]):
            with self.assertRaisesRegex(ValueError, "clean"):
                rr.source()
        with patch.object(rr.subprocess, "check_output", side_effect=[b"", ids, b""]):
            with self.assertRaisesRegex(ValueError, "missing"):
                rr.source()
        with patch.object(rr.subprocess, "check_output", side_effect=[b"", ids, tracked]):
            self.assertEqual(rr.source(), REVISION)

    def test_invalid_vectors_seeds_and_ids(self):
        for seed in (-1, True, 2**32, 0.1):
            with self.assertRaisesRegex(ValueError, "seed"):
                rr.plan(str(uuid4()), rr.utc(), REVISION, "3.12.0", seed, CONTROL)
        for vector in ([0] * 4, CONTROL + [0], [50] * 3 + [0] * 8, [1] + [0] * 10,
                       [False] + [0] * 10, [50.0] + [0] * 10):
            with self.assertRaisesRegex(ValueError, "vector"):
                rr.plan(str(uuid4()), rr.utc(), REVISION, "3.12.0", 0, vector)
        for name in ("../other", "", "old-run", "AAAAAAAA-AAAA-4AAA-AAAA-AAAAAAAAAAAA", str(uuid4()) + "/more"):
            with self.assertRaisesRegex(ValueError, "UUIDv4"):
                rr.directory(name)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for name in rr.INPUTS:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, path)
        for setting in (patch.object(rr, "ROOT", self.root), patch.object(rr, "source", return_value=REVISION)):
            setting.start()
            self.addCleanup(setting.stop)

    def create(self):
        return rr.initialize(42, CONTROL)

    def test_cli_round_trip_and_external_digest(self):
        with patch.object(sys, "argv", ["record_run", "init", "--seed", "42"]), patch("builtins.print") as out:
            self.assertEqual(rr.main(), 0)
        receipt = json.loads(out.call_args.args[0])
        self.assertIsNone(receipt["readiness_passed"])
        args = ["record_run", "verify", receipt["run_id"], "--expect"]
        for digest, expected in ((receipt["head_sha256"], 0), ("0" * 64, 1)):
            with patch.object(sys, "argv", [*args, digest]), patch("builtins.print"):
                self.assertEqual(rr.main(), expected)
        path = rr.directory(receipt["run_id"])
        (path / ".env").write_text("private sentinel")
        with self.assertRaisesRegex(ValueError, "Unexpected file"):
            rr.verify(receipt["run_id"])

    def test_unique_runs_and_stable_scenario(self):
        a, b = self.create(), self.create()
        self.assertNotEqual(a, b)
        self.assertEqual(UUID(a).version, 4)
        one, receipt, head = rr.verify(a)
        self.assertIsNone(receipt)
        two, _, other = rr.verify(b)
        self.assertNotEqual(head, other)
        self.assertEqual(one["scenario_sha256"], two["scenario_sha256"])
        command = [150, 0, 0, 0, 0, 0, 0, 0, 0, 0, 50]
        fault, _, _ = rr.verify(rr.initialize(2**32 - 1, command))
        self.assertNotEqual(one["scenario_sha256"], fault["scenario_sha256"])
        self.assertEqual(fault["delays_ms"], command)
        self.assertEqual(set(fault), set(rr.FIELDS))

    def test_only_reviewed_files_and_no_credentials(self):
        for name in (".env", "ops/local.env", "apps/store/seed/password.txt"):
            (self.root / name).write_text("private sentinel")
        run = self.create()
        path = rr.directory(run)
        files = [p for p in path.rglob("*") if p.is_file()]
        self.assertEqual(len(files), len(rr.INPUTS) + 1)
        self.assertFalse(any(b"private sentinel" in p.read_bytes() for p in files))
        (path / "inputs/extra").write_text("unexpected")
        with self.assertRaisesRegex(ValueError, "Unexpected archived"):
            rr.verify(run)

    def test_modified_input_rejected_before_publication(self):
        path = self.root / "ops/versions.env"
        path.write_text("changed")
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.create()
        path.unlink()
        with self.assertRaisesRegex(ValueError, "Missing input"):
            self.create()
        self.assertFalse((self.root / "runs").exists())

    def test_collision_never_replaces_a_run(self):
        run = self.create()
        _, _, head = rr.verify(run)
        with patch.object(rr, "uuid4", return_value=UUID(run)), self.assertRaises(FileExistsError):
            rr.initialize(43, CONTROL)
        rr.verify(run, head)

    def test_competing_writers_publish_one_whole_record(self):
        dest = self.root / "receipt.json"

        def attempt(n):
            try:
                rr.publish(dest, rr.encode({"writer": n}))
                return n
            except FileExistsError:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            winners = [n for n in pool.map(attempt, range(8)) if n is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(json.loads(dest.read_bytes()), {"writer": winners[0]})

    def test_failed_flush_leaves_no_visible_manifest(self):
        run = uuid4()
        with patch.object(rr, "uuid4", return_value=run), \
                patch.object(rr.os, "fsync", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.create()
        path = rr.directory(str(run))
        self.assertFalse((path / "run.json").exists())
        self.assertEqual(list(path.rglob(".pending-*")), [])
        with self.assertRaises(FileNotFoundError):
            rr.verify(str(run))

    def test_interruption_preserves_last_good_record(self):
        run = self.create()
        path = rr.directory(run)
        original = (path / "run.json").read_bytes()
        _, _, head = rr.verify(run)
        with patch("check_readiness.preflight"), patch.object(rr.os, "link", side_effect=OSError("interrupted")), \
                self.assertRaises(OSError):
            rr.readiness(run, "default")
        self.assertEqual(original, (path / "run.json").read_bytes())
        self.assertFalse((path / "readiness.json").exists())
        self.assertIsNone(rr.verify(run, head)[1])

    def test_failed_gate_is_preserved_and_cannot_turn_green(self):
        run = self.create()
        with patch("check_readiness.preflight", side_effect=rr.CheckError("blocked")), \
                self.assertRaises(rr.CheckError):
            rr.readiness(run, "default")
        _, stage, head = rr.verify(run)
        self.assertFalse(stage["passed"])
        with patch("check_readiness.preflight") as gate, self.assertRaisesRegex(ValueError, "already"):
            rr.readiness(run, "default")
        gate.assert_not_called()
        rr.verify(run, head)

    def test_success_and_foreign_receipt(self):
        one, two = self.create(), self.create()
        with patch("check_readiness.preflight") as gate:
            rr.readiness(one, "default")
            gate.assert_called_once_with("default")
        _, stage, head = rr.verify(one)
        self.assertTrue(stage["passed"])
        receipt = rr.directory(one) / "readiness.json"
        shutil.copyfile(receipt, rr.directory(two) / receipt.name)
        with self.assertRaisesRegex(ValueError, "foreign"):
            rr.verify(two)
        receipt.unlink()
        with self.assertRaisesRegex(ValueError, "retained"):
            rr.verify(one, head)

    def test_rehashed_wrong_profile_order_graph_or_stream(self):
        run = self.create()
        path = rr.directory(run) / "run.json"
        original = json.loads(path.read_bytes())
        for key in ("profile", "target_order", "delays_ms", "graph", "streams", "scenario_sha256", "schema_version"):
            row = deepcopy(original)
            if key == "target_order":
                row[key].reverse()
            elif key == "delays_ms":
                row[key] = [0] * 4
            elif key == "graph":
                row[key]["sha256"] = "0" * 64
            elif key == "streams":
                row[key][0]["sha256"] = "0" * 64
            else:
                row[key] = "changed"
            del row["manifest_sha256"]
            row["manifest_sha256"] = rr.digest(row)
            path.write_bytes(rr.encode(row))
            with self.assertRaises(ValueError, msg=key):
                rr.verify(run)

    def test_archive_damage_and_missing_graph(self):
        run = self.create()
        path = rr.directory(run)
        graph = path / "inputs" / rr.FIXED["graph"]["path"]
        graph.write_bytes(b"{}\n")
        with self.assertRaisesRegex(ValueError, "checksum"):
            rr.verify(run)
        graph.unlink()
        with self.assertRaisesRegex(ValueError, "Missing input"):
            rr.verify(run)

    def test_git_change_during_freeze(self):
        other = {**REVISION, "commit": "c" * 40}
        with patch.object(rr, "source", side_effect=[REVISION, other]), self.assertRaisesRegex(ValueError, "changed"):
            self.create()
        self.assertEqual(list(self.root.rglob("run.json")), [])

    def test_path_escape_and_linked_inputs(self):
        for name in ("../other", self.root / "outside"):
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                rr.safe_path(self.root, name)
        file = self.root / "contracts/http.json"
        with patch.object(Path, "resolve", autospec=True, side_effect=lambda p: self.root / "other" if p == file else p):
            with self.assertRaisesRegex(ValueError, "Linked"):
                self.create()


if __name__ == "__main__":
    unittest.main()
