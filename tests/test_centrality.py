"""An independent path oracle, filter boundaries and verified offline replay."""
from contextlib import redirect_stderr, redirect_stdout
from fractions import Fraction
from hashlib import sha256
import io
from itertools import permutations
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import rank_targets as cli
import record_run as rr
from fault_discovery.centrality import betweenness, review
import test_topology_sources as fixtures


def enumerate_paths(nodes, edges):
    """Enumerate simple paths, then divide credit among all shortest ones."""
    scores = dict.fromkeys(nodes, Fraction(0))
    scale = (len(nodes) - 1) * (len(nodes) - 2)
    for source in nodes:
        paths = {v: [] for v in nodes}
        pending = [(source,)]
        while pending:
            path = pending.pop()
            for a, b in edges:
                if a == path[-1] and b not in path:
                    child = path + (b,)
                    paths[b].append(child)
                    pending.append(child)
        for group in paths.values():
            if not group:
                continue
            length = min(map(len, group))
            shortest = [p for p in group if len(p) == length]
            for path in shortest:
                for v in path[1:-1]:
                    scores[v] += Fraction(1, len(shortest) * scale)
    return scores


class CentralityTests(unittest.TestCase):
    def test_all_directed_graphs_on_four_nodes(self):
        nodes = "abcd"
        possible = list(permutations(nodes, 2))
        for mask in range(1 << len(possible)):
            edges = [e for i, e in enumerate(possible) if mask & (1 << i)]
            self.assertEqual(betweenness(nodes, edges), enumerate_paths(nodes, edges), edges)

    def test_equal_routes_and_repeated_dependencies(self):
        edges = [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")]
        scores = betweenness("abcd", edges + [("a", "c")])
        self.assertEqual(scores, dict(a=0, b=Fraction(1, 12), c=Fraction(1, 12), d=0))
        self.assertEqual(betweenness("abcd", edges + [("a", "d")]), dict.fromkeys("abcd", 0))

    def test_unequal_numbers_of_paths_through_predecessors(self):
        edges = [("a", "b"), ("a", "c"), ("a", "d"), ("b", "e"), ("c", "e"),
                 ("d", "f"), ("e", "g"), ("f", "g")]
        self.assertEqual(betweenness("abcdefg", edges), enumerate_paths("abcdefg", edges))

    def test_exact_threshold(self):
        edges = [("a", "b"), ("a", "c"), ("b", "d"), ("c", "e"), ("d", "f")]
        result = review("abcdef", edges)["filter"]
        self.assertEqual(result["coverage"], "4/5")
        self.assertEqual(result["selected"], ["b", "d"])

    def test_boundary_ties_keep_all_peers(self):
        edges = list(zip("abcdef", "bcdefg"))
        for order in ("abcdefg", "gfedcba"):
            result = review(order, edges)["filter"]
            self.assertEqual(result["selected"], list(order[1:-1]))
            self.assertEqual(result["coverage"], "1")

    def test_minimum_includes_zero_score_ties(self):
        result = review("abc", [("a", "b"), ("b", "c")])
        self.assertEqual(result["ranking"][0]["normalized"], "1/2")
        self.assertEqual(result["filter"]["selected"], list("abc"))

    def test_no_mass_keeps_every_target_without_dividing_by_zero(self):
        for nodes, edges in (("x", []), ("yx", [("y", "x")]), ("abc", []),
                             ("abc", list(permutations("abc", 2)))):
            result = review(nodes, edges)["filter"]
            self.assertIsNone(result["coverage"])
            self.assertEqual(result["selected"], list(nodes))
            self.assertEqual(result["excluded"], [])

    def test_invalid_graph(self):
        for nodes, edges in [([], []), ("xx", []), ([" "], []), ("ab", [("a", "a")]), ("ab", [("a", "c")])]:
            with self.assertRaises(ValueError):
                review(nodes, edges)


class RankingTests(unittest.TestCase):
    def invoke(self, *args, success=True):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(args), 0 if success else 1, err.getvalue())
        if success:
            return json.loads(out.getvalue())
        self.assertEqual(out.getvalue(), "")
        self.assertIn("Cannot rank targets", err.getvalue())

    def test_design_graph_and_full_coordinate_order(self):
        result = self.invoke("reference")
        self.assertEqual(result["source"]["kind"], "reference")
        self.assertEqual(result["full_targets"], rr.FIXED["target_order"])
        self.assertEqual(result["normalizer"], 90)
        scores = {row["target"]: Fraction(row["normalized"]) for row in result["ranking"]}
        expected = dict.fromkeys(result["full_targets"], 0)
        expected.update(order=5, catalog=3, pricing=3, inventory=3, payment=2)
        self.assertEqual(scores, {v: Fraction(x, 90) for v, x in expected.items()})
        pairs = {(a, b) for group in fixtures.store.GRAPH.values() for edges in group.values() for a, b in edges}
        self.assertEqual(scores, enumerate_paths(result["full_targets"], pairs))
        self.assertEqual(list(scores)[:5], ["order", "catalog", "inventory", "pricing", "payment"])
        policy = result["filter"]
        self.assertEqual(policy["selected"], ["catalog", "inventory", "pricing", "order"])
        self.assertEqual(policy["excluded"], ["gateway", "payment", "catalog-db", "inventory-db",
                                               "pricing-db", "order-db", "payment-db"])
        self.assertEqual((policy["retained_raw"], policy["total_raw"], policy["coverage"]), ("14", "16", "7/8"))

    def test_control_requires_both_digests_and_intact_evidence(self):
        reference = self.invoke("reference")
        _, both, _ = fixtures.store.capture()
        calls = fixtures.matrix(both, fixtures.archive.fixture()[2]["before"])
        run_id = fixtures.archive.RUN
        with tempfile.TemporaryDirectory() as tmp, patch.object(rr, "ROOT", Path(tmp).resolve()):
            archive = fixtures.create_archive(rr.ROOT, calls)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(fixtures.cli.freeze(run_id, archive), 0)
            path = rr.ROOT / "runs/graphs" / (run_id + ".json")
            data = path.read_bytes()
            digest = sha256(data).hexdigest()
            args = ["control", run_id, "--archive-sha256", archive, "--graph-sha256"]
            result = self.invoke(*args, digest)
            self.assertEqual(result["source"]["kind"], "control")
            for key in ("topology_sha256", "full_targets", "ranking", "filter"):
                self.assertEqual(result[key], reference[key])
            self.invoke(*args, "0" * 64, success=False)
            self.invoke("control", run_id, "--archive-sha256", "0" * 64, "--graph-sha256", digest, success=False)
            self.assertEqual(path.read_bytes(), data)
            path.write_bytes(data + b" ")
            self.invoke(*args, digest, success=False)
            path.write_bytes(data)
            metrics = rr.ROOT / "runs/load" / run_id / "metrics.json"
            metrics.write_bytes(b"{}")
            self.invoke(*args, digest, success=False)


if __name__ == "__main__":
    unittest.main()
