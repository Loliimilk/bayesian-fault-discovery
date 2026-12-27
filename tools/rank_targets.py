"""Rank the pinned reference or replay a verified control graph offline."""
import argparse
from hashlib import sha256
import json
import sys

from bootstrap_kind import CheckError, require
import freeze_topology
import record_run as rr
from fault_discovery.centrality import review


def reference():
    spec = rr.FIXED["graph"]
    routes = freeze_topology.read_hashed(rr.ROOT, spec["path"], spec["sha256"])
    registry = freeze_topology.read_hashed(rr.ROOT, "contracts/targets.json", rr.INPUTS["contracts/targets.json"])
    nodes = [target["name"] for target in registry["targets"]]
    require(nodes == rr.FIXED["target_order"] and registry["profile"] == rr.FIXED["profile"],
            "Unexpected target registry")
    by_route = {route: sorted([protocol, a, b] for protocol, pairs in groups.items() for a, b in pairs)
                for route, groups in routes.items()}
    edges = sorted({tuple(edge) for group in by_route.values() for edge in group})
    graph = dict(profile=registry["profile"], nodes=nodes, edges=edges, routes=by_route)
    return graph, {"kind": "reference", "reference_sha256": spec["sha256"]}


def control(run_id, archive_sha256, graph_sha256):
    # Recompute from the archived counters. A digest of a standalone JSON file
    # cannot establish that the graph came from an admitted zero-delay control.
    graph = freeze_topology.report(run_id, archive_sha256)
    require(not graph["problems"], "Graph verification failed")
    data = rr.encode(graph)
    require(sha256(data).hexdigest() == graph_sha256, "Graph digest mismatch")
    path = rr.safe_path(rr.ROOT, "runs/graphs/" + run_id + ".json")
    require(path.read_bytes() == data, "Stored graph differs from replay")
    return graph, {"kind": "control", "run_id": run_id, "archive_sha256": archive_sha256,
                   "graph_sha256": graph_sha256, "reference_sha256": graph["reference_sha256"]}


def rank(graph, source):
    pairs = [(caller, target) for _, caller, target in graph["edges"]]
    result = review(graph["nodes"], pairs)
    topology = {key: graph[key] for key in ("profile", "nodes", "edges", "routes")}
    return dict(version=1, profile=graph["profile"], source=source,
                topology_sha256=rr.digest(topology), **result)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("reference", help="Use the design graph only")
    run = modes.add_parser("control", help="Verify a frozen graph and its control archive")
    run.add_argument("run_id")
    run.add_argument("--archive-sha256", required=True)
    run.add_argument("--graph-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        inputs = reference() if args.mode == "reference" else control(
            args.run_id, args.archive_sha256, args.graph_sha256)
        print(json.dumps(rank(*inputs), indent=2))
    except (CheckError, OSError, KeyError, TypeError, IndexError, ValueError, AttributeError) as error:
        print("Cannot rank targets.", str(error)[:200], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
