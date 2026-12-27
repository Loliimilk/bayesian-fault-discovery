"""Freeze a reproducible store graph from one verified no-fault archive."""
import argparse
from hashlib import sha256
import json

from bootstrap_kind import CheckError, require
import kind_load
import load_evidence
import record_run as rr
from fault_discovery.topology_sources import observed, reconcile


def read_hashed(directory, name, expected):
    data = rr.safe_path(directory, name).read_bytes()
    require(sha256(data).hexdigest() == expected, "Changed graph input: " + name)
    return json.loads(data)


def report(run_id, expected):
    plan, receipt, head, docs = kind_load.render(run_id)
    require(receipt and receipt["passed"] and plan["delays_ms"] == [0] * 11, "Expected an admitted control")
    directory = rr.safe_path(rr.ROOT, "runs/load/" + run_id)
    verified = load_evidence.verify(directory, plan, head, docs, expected)
    archive = read_hashed(directory, "archive.json", expected)
    context = read_hashed(directory, "context.json", archive["files"]["context.json"])
    metrics = read_hashed(directory, "metrics.json", archive["files"]["metrics.json"])
    inputs = rr.safe_path(rr.directory(run_id), "inputs")
    registry = read_hashed(inputs, "contracts/targets.json", rr.INPUTS["contracts/targets.json"])
    reference = read_hashed(inputs, plan["graph"]["path"], plan["graph"]["sha256"])
    score = verified["score"]
    require(score["D"] is not None, "Two valid client scores are required")
    require("configuration" in context and "calls" in metrics, "Missing configuration or route counters")
    require(metrics["end_seconds"] == score["covered_until_ms"] / 1000, "Telemetry window mismatch")
    measured = observed(metrics["calls"], metrics["raw"], context["before"], score["window_ms"])
    graph = reconcile(context["configuration"], measured, registry, reference)
    require(graph["nodes"] == plan["target_order"], "Node order differs from trial manifest")
    if not score["control_client_pass"]:
        graph["problems"].append("client control failed")
    if not verified["journals"]["settled"]:
        graph["problems"].append("journal check failed")
    graph["problems"].extend(verified["telemetry_problems"])
    topology = {key: graph[key] for key in ("profile", "nodes", "edges", "routes")}
    graph.update(version=1, topology_sha256=rr.digest(topology), run_id=run_id,
                 capture_id=archive["capture_id"], archive_sha256=expected,
                 manifest_sha256=plan["manifest_sha256"], reference_sha256=plan["graph"]["sha256"],
                 source=plan["source"], window_ms=score["window_ms"])
    return graph


def freeze(run_id, expected, verify=None):
    graph = report(run_id, expected)
    if graph["problems"]:
        print(json.dumps(graph, indent=2))
        return 2
    path = rr.safe_path(rr.ROOT, "runs/graphs/" + run_id + ".json")
    data = rr.encode(graph)
    digest = sha256(data).hexdigest()
    if verify is None:
        rr.publish(path, data)
    else:
        require(digest == verify, "Recomputed graph differs from retained digest")
    require(path.read_bytes() == data, "Stored graph differs from recomputed graph")
    print(json.dumps({"run_id": run_id, "graph_sha256": digest, "topology_sha256": graph["topology_sha256"],
                      "nodes": len(graph["nodes"]),
                      "edges": len(graph["edges"])}))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--expect", required=True, help="Independently retained control archive SHA-256")
    parser.add_argument("--verify", help="Replay and compare against a retained graph SHA-256 without writing")
    args = parser.parse_args()
    try:
        return freeze(args.run_id, args.expect, args.verify)
    except FileExistsError:
        print("Graph already exists. Use --verify with the retained graph digest.")
    except CheckError as error:
        print("Cannot freeze graph.", error)
    except (OSError, KeyError, TypeError, IndexError, ValueError, AttributeError) as error:
        print("Invalid graph evidence.", str(error)[:200])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
