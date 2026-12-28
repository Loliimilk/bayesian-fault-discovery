"""Verify the shipped synthetic search, including the two offline entry points."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fault_discovery.replay import describe, replay, replay_file
from fault_discovery.search import ClientSearch


ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = ROOT / "examples/search.json"


def example():
    return json.loads(EXAMPLE.read_bytes())


def cli(*args):
    return subprocess.run([sys.executable, "-B", "-m", "fault_discovery", *args],
                          cwd=ROOT, text=True, capture_output=True, timeout=60)


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.data = example()
        self.steps = self.data["steps"]

    def reject(self, obj, changes):
        for key, value in changes.items():
            original = obj[key]
            with self.subTest(field=key):
                obj[key] = value
                try:
                    with self.assertRaises(ValueError):
                        replay(self.data)
                finally:
                    obj[key] = original

    def test_control_roles_phases_and_budget(self):
        report = replay_file(EXAMPLE)
        self.assertTrue(report["synthetic_only"])
        steps = report["steps"]
        self.assertEqual([s["phase"] for s in steps],
                         ["opening", "start", "start", "first", "cap", "improve", "coverage", "closing"])
        self.assertEqual([s["outcome"]["spent"] for s in steps], [0, 1, 2, 3, 4, 5, 6, 6])
        self.assertEqual([s["outcome"]["D"] for s in steps], [-0.6, -0.6, -0.25, 0.25, 0.5, 0.5, -0.2, -0.6])
        self.assertTrue(all(s["reason"] and len(s["delays_ms"]) == 11 for s in steps))
        self.assertEqual(len({s["command_id"] for s in steps[1:-1]}), 6)
        self.assertEqual(steps[3]["operations"]["browse"]["F"], 4)
        self.assertEqual(steps[3]["operations"]["checkout"]["A"], 318)
        self.assertEqual(steps[5]["active_delays_ms"], {"gateway": 50})
        self.assertEqual(report["summary"], dict(controls={"opening": True, "closing": True},
                                                  spent=6, usable=6, breaches=3, comparison_eligible=True))

    def test_suggest_only_sees_preceding_fault_responses(self):
        prefixes = []
        suggest = ClientSearch.suggest

        def inspect(search):
            prefixes.append([row.deviation for row in search.observations])
            return suggest(search)

        original = deepcopy(self.data)
        with patch.object(ClientSearch, "suggest", inspect):
            report = replay(self.data)
        values = [-0.6, -0.25, 0.25, 0.5, 0.5, -0.2]
        self.assertEqual(prefixes, [values[:i] for i in range(7)])
        for i, step in enumerate(report["steps"][1:], 1):
            self.assertEqual(step["history"], [s["run_id"] for s in self.steps[1:i]])
        self.assertEqual(self.data, original)

    def test_forecast_tolerances_preserve_recomputed_values(self):
        selected = self.steps[3]["decision"]["selected"]
        mean = selected["mean"]
        selected["mean"] += 0.9e-12
        selected["latent_variance"] *= 1 + 0.9e-10
        result = replay(self.data)
        self.assertEqual(result["steps"][3]["decision"]["selected"]["mean"], mean)
        self.reject(selected, {"probability": 0.1, "z": float("inf"), "score": False,
                               "mean": mean + 3e-12, "latent_variance": 0.9})

    def test_decisions_and_reference_choices_are_not_trusted(self):
        decision = self.steps[4]["decision"]
        self.reject(decision, {"phase": "first", "training": [1, 2, 4], "eligible": 1430,
                               "ties": 0, "best_cost": 0.0, "frozen": "other", "selected": None})
        self.reject(decision["shadow"], {"command_id": "other", "mean": 5.0})

    def test_command_identity_vector_and_unrounded_cost(self):
        point = self.steps[1]
        self.reject(point, {"command_id": self.steps[2]["command_id"], "cost": point["cost"] + 1e-14,
                            "delays_ms": [0]*11, "run_id": "closing", "role": "opening"})

    def test_registry_graph_and_permutation(self):
        config = self.data["config"]
        self.reject(config, {"target_order": config["target_order"][::-1], "profile": "other",
                             "seed": 41, "generator": "other", "order": config["order"][::-1]})
        self.reject(config["graph"], {"path": "other.json", "sha256": "0"*64})

    def test_model_and_budget(self):
        self.reject(self.data["config"], {"lengths": [0.2]*11, "noise_variance": 0.09, "budget": 3})
        self.reject(self.steps[0]["expected"], {"spent": 1, "debit": False, "control_pass": False})
        self.reject(self.data["summary"], {"breaches": 2, "comparison_eligible": False})

    def test_window_and_separate_operation_counts(self):
        self.reject(self.steps[1], {"window_ms": [5001, 45001], "operations": {}})
        browse = self.steps[3]["operations"]["browse"]
        self.reject(browse, {"A": 319, "F": 3, "success_ms": [[210, 316000]]})
        self.reject(self.steps[0]["operations"]["checkout"], {"F": False, "success_ms": [[5001, 320]]})

    def test_change_in_non_dominant_route_still_invalidates_input_digest(self):
        self.steps[3]["operations"]["checkout"]["success_ms"][0][0] += 1
        with self.assertRaisesRegex(ValueError, "input digest"):
            replay(self.data)

    def test_reject_incomplete_or_foreign_data(self):
        self.reject(self.data, {"format": "search-v1", "steps": self.steps[:-1]})
        self.steps[0]["operations"]["browse"] = {"A": 303, "F": 0, "success_ms": [[200, 303]]}
        with self.assertRaisesRegex(ValueError, "Opening control"):
            replay(self.data)

    def test_failed_closing_is_descriptive_only(self):
        last = self.steps[-1]
        last["operations"]["browse"] = {"A": 303, "F": 0, "success_ms": [[190, 303]]}
        last["expected"]["control_pass"] = False
        self.data["summary"]["controls"]["closing"] = False
        self.data["summary"]["comparison_eligible"] = False
        inputs = [self.data["config"], [[s["window_ms"], s["operations"]] for s in self.steps]]
        raw = json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()
        self.data["inputs_sha256"] = sha256(raw).hexdigest()
        result = replay(self.data)
        self.assertFalse(result["summary"]["comparison_eligible"])
        self.assertEqual(result["summary"]["spent"], 6)

    def test_cli_replays_twice_without_modifying_input(self):
        original = EXAMPLE.read_bytes()
        first = cli("--replay-client-bo", "examples/search.json")
        second = cli("--replay-client-bo", "examples/search.json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(first.stdout), json.loads(second.stdout))
        self.assertEqual(EXAMPLE.read_bytes(), original)

    def test_cli_space_matches_first_choice(self):
        result = cli("--client-space", "--budget", "50", "--random-seed", "42")
        self.assertEqual(result.returncode, 0, result.stderr)
        info = json.loads(result.stdout)
        self.assertEqual(info["counts"], dict(singles=55, pairs=1375, total=1430))
        self.assertEqual(info["within_cap"], 880)
        self.assertEqual(info["first_command"], self.steps[1]["command_id"])
        self.assertEqual(info["order_sha256"], describe(6, 42)["order_sha256"])

    def test_cli_refuses_overrides_and_duplicate_fields(self):
        result = cli("--replay-client-bo", "examples/search.json", "--budget", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(result.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "duplicate.json"
            path.write_bytes(b'{"format":"one","format":"two"}')
            result = cli("--replay-client-bo", str(path))
            self.assertEqual(result.returncode, 1)
            self.assertIn("Duplicate JSON field", result.stderr)
            self.assertFalse(result.stdout)
