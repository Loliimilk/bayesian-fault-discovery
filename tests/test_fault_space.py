"""Cross-check sparse generation, command identity and the trial boundary."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import io
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import inspect_space as cli
import record_run as rr
from fault_discovery.fault_space import DelayCommand, DelaySpace, counts
import test_topology_sources as fixtures


class SpaceTests(unittest.TestCase):
    def test_sizes_and_uniqueness(self):
        space = cli.store_space()
        for size, singles, pairs in [(1, 5, 0), (2, 10, 25), (4, 20, 150), (11, 55, 1375)]:
            with self.subTest(size=size):
                commands = list(space.commands(space.target_order[:size]))
                self.assertEqual(counts(size), dict(singles=singles, pairs=pairs, total=singles + pairs))
                self.assertEqual(len(commands), singles + pairs)
                self.assertEqual(sum(c.active_count == 1 for c in commands), singles)
                self.assertEqual(sum(c.active_count == 2 for c in commands), pairs)
                self.assertEqual(len({c.delays_ms for c in commands}), len(commands))
                self.assertEqual(len({c.command_id for c in commands}), len(commands))
                self.assertNotIn(space.control, commands)

    def test_independent_dense_oracle_on_small_registries(self):
        for size in range(1, 6):
            order = tuple(f"node-{i}" for i in range(size))
            space = DelaySpace("fixture", order)
            expected = {v for v in product((0, 50, 150, 400, 800, 1500), repeat=size)
                        if 1 <= sum(x > 0 for x in v) <= 2}
            self.assertEqual({c.delays_ms for c in space.commands()}, expected)

    def test_every_command_and_control_fit_the_trial_contract(self):
        space = cli.store_space()
        revision = dict(commit="a" * 40, tree="b" * 40, dirty=False)
        hashes = set()
        for cmd in [space.control, *space.commands()]:
            plan = rr.plan(fixtures.archive.RUN, "2026-01-01T00:00:00.000000Z",
                           revision, "3.12.0", 42, list(cmd.delays_ms))
            self.assertEqual(tuple(plan["target_order"]), space.target_order)
            self.assertEqual(tuple(plan["delays_ms"]), cmd.delays_ms)
            hashes.add(plan["scenario_sha256"])
        self.assertEqual(len(hashes), 1431)

    def test_filter_is_an_ordered_subsequence_with_unchanged_ids(self):
        space = cli.store_space()
        selected = ["payment-db", "order"]
        small = list(space.commands(selected))
        full = [cmd for cmd in space.commands()
                if all(ms == 0 or name in selected for name, ms in zip(space.target_order, cmd.delays_ms))]
        self.assertEqual(small, list(space.commands(selected[::-1])))
        self.assertEqual([cmd.command_id for cmd in small], [cmd.command_id for cmd in full])
        self.assertEqual(small[0].delays_ms, (0, 0, 0, 0, 50, 0, 0, 0, 0, 0, 0))
        self.assertEqual(small[-1].delays_ms, (0, 0, 0, 0, 1500, 0, 0, 0, 0, 0, 1500))
        self.assertEqual(space.control.delays_ms, (0,) * 11)

    def test_identity_binds_version_profile_order_and_vector(self):
        space = DelaySpace("demo", ("a", "b"))
        cmd = DelayCommand(space, (50, 150))
        key = sha256(b'["demo",["a","b"]]').hexdigest()
        self.assertEqual(cmd.command_id, f"delay-v1:{key}:50,150")
        for other in (DelayCommand(space, (150, 50)),
                      DelayCommand(DelaySpace("demo", ("b", "a")), (50, 150)),
                      DelayCommand(DelaySpace("other", ("a", "b")), (50, 150))):
            self.assertNotEqual(other.command_id, cmd.command_id)

    def test_invalid_registries_and_selections(self):
        for names in ((), ("x", "x"), ("",), (" x",), ("x", 1), "abc", {"a", "b"}):
            with self.assertRaises(ValueError):
                DelaySpace("demo", names)
        space = cli.store_space()
        for bad in ([], ["order", "order"], ["missing"], "order", ["order", False]):
            with self.assertRaises(ValueError):
                list(space.commands(bad))
        for size in (-1, 0, True, 2.0):
            with self.assertRaises(ValueError):
                counts(size)

    def test_no_rounding_aliases_or_extra_targets(self):
        space = DelaySpace("demo", ("a", "b", "c"))
        for bad in ((50,), (0, 0, 0, 0), [50, 0, 0], (50, 50, 50), (True, 0, 0),
                    (False, 0, 0), (50.0, 0, 0), ("50", 0, 0), (-50, 0, 0), (149, 0, 0)):
            with self.assertRaises(ValueError):
                DelayCommand(space, bad)


class InspectionTests(unittest.TestCase):
    def invoke(self, *args, success=True):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(args), 0 if success else 1, err.getvalue())
        if not success:
            self.assertEqual(out.getvalue(), "")
            self.assertIn("Cannot inspect delay space", err.getvalue())
            return
        if "--commands" in args:
            return [json.loads(line) for line in out.getvalue().splitlines()]
        return json.loads(out.getvalue())

    def test_full_export_and_reference_filter(self):
        full = self.invoke()
        self.assertEqual(full["selection_source"], {"kind": "full"})
        self.assertEqual(full["selected"], rr.FIXED["target_order"])
        self.assertEqual(full["counts"]["total"], 1430)
        filtered = self.invoke("--ranked-reference")
        self.assertEqual(filtered["selection_source"]["kind"], "reference")
        self.assertEqual(filtered["selected"], ["catalog", "inventory", "pricing", "order"])
        self.assertEqual(filtered["counts"]["total"], 170)
        self.assertEqual(filtered["control"], full["control"])
        for args, summary in [((), full), (("--ranked-reference",), filtered)]:
            rows = self.invoke(*args, "--commands")
            self.assertEqual(len(rows), summary["counts"]["total"])
            self.assertNotIn(summary["control"], rows)
            ids = "".join(row["command_id"] + "\n" for row in rows)
            self.assertEqual(sha256(ids.encode("ascii")).hexdigest(), summary["ordered_ids_sha256"])

    def test_manual_selection_and_contract_drift(self):
        report = self.invoke("--targets", "payment-db", "inventory")
        self.assertEqual(report["selected"], ["inventory", "payment-db"])
        self.assertEqual(report["counts"]["total"], 35)
        self.invoke("--targets", "pricing", "pricing", "--commands", success=False)
        with patch.dict(rr.FIELDS["delays_ms"], maxContains=3):
            self.invoke(success=False)
        with patch.dict(rr.FIXED, target_order=list(reversed(rr.FIXED["target_order"]))):
            self.invoke(success=False)

    def test_control_replay_matches_reference_without_fallback(self):
        ref = self.invoke("--ranked-reference")
        _, both, _ = fixtures.store.capture()
        calls = fixtures.matrix(both, fixtures.archive.fixture()[2]["before"])
        run_id = fixtures.archive.RUN
        with tempfile.TemporaryDirectory() as tmp, patch.object(rr, "ROOT", Path(tmp).resolve()):
            registry = "contracts/targets.json"
            rr.publish(rr.ROOT / registry, (ROOT / registry).read_bytes())
            archive = fixtures.create_archive(rr.ROOT, calls)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(fixtures.cli.freeze(run_id, archive), 0)
            path = rr.ROOT / "runs/graphs" / (run_id + ".json")
            digest = sha256(path.read_bytes()).hexdigest()
            report = self.invoke("--ranked-control", run_id, archive, digest)
            self.assertEqual(report["selection_source"]["kind"], "control")
            self.assertEqual(report["ordered_ids_sha256"], ref["ordered_ids_sha256"])
            self.invoke("--ranked-control", run_id, archive, "0" * 64, "--commands", success=False)


if __name__ == "__main__":
    unittest.main()
