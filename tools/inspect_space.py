"""Inspect the delay grid offline without submitting a trial."""
import argparse
from hashlib import sha256
import json
import sys

from bootstrap_kind import CheckError, require
import freeze_topology
import rank_targets
import record_run as rr
from fault_discovery.fault_space import DelaySpace, LEVELS_MS, MAX_ACTIVE, VERSION, counts


def store_space():
    """Fail closed if the optimizer and the trial contract disagree."""
    registry = freeze_topology.read_hashed(
        rr.ROOT, "contracts/targets.json", rr.INPUTS["contracts/targets.json"])
    order = [target["name"] for target in registry["targets"]]
    grid = rr.FIELDS["delays_ms"]
    require(registry["profile"] == rr.FIXED["profile"] and order == rr.FIXED["target_order"],
            "Unexpected target registry")
    require(grid["minItems"] == grid["maxItems"] == len(order)
            and grid["minContains"] == 0 and grid["maxContains"] == MAX_ACTIVE
            and grid["items"]["enum"] == list(LEVELS_MS), "Unexpected delay grid")
    return DelaySpace(registry["profile"], tuple(order))


def resolve(space, args):
    if args.ranked_reference or args.ranked_control:
        inputs = (rank_targets.reference() if args.ranked_reference
                  else rank_targets.control(*args.ranked_control))
        ranking = rank_targets.rank(*inputs)
        require(ranking["profile"] == space.profile and tuple(ranking["full_targets"]) == space.target_order,
                "Ranking and registry disagree")
        source = {**ranking["source"], "topology_sha256": ranking["topology_sha256"]}
        return space.selection(ranking["filter"]["selected"]), source
    return space.selection(args.targets), {"kind": "manual" if args.targets else "full"}


def row(command):
    return {"command_id": command.command_id, "delays_ms": command.delays_ms,
            "cost": command.cost, "within_cap": command.within_cap}


def describe(space, selected, source):
    digest = sha256()
    observed = [0, 0, 0]
    qualifying = [0, 0, 0]
    for command in space.commands(selected):
        observed[command.active_count] += 1
        if command.within_cap:
            qualifying[command.active_count] += 1
        digest.update((command.command_id + "\n").encode("ascii"))
    expected = counts(len(selected))
    require(observed == [0, expected["singles"], expected["pairs"]], "Unexpected command counts")
    return {
        "version": VERSION, "profile": space.profile, "target_order": space.target_order,
        "levels_ms": LEVELS_MS, "max_active": MAX_ACTIVE, "selection_source": source,
        "selected": selected, "counts": expected, "control": row(space.control),
        "cost_cap": space.cost_cap,
        "within_cap": {"singles": qualifying[1], "pairs": qualifying[2], "total": sum(qualifying)},
        "ordered_ids_sha256": digest.hexdigest(),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--targets", nargs="+", help="Restrict active targets by name")
    group.add_argument("--ranked-reference", action="store_true", help="Filter using the pinned reference")
    group.add_argument("--ranked-control", nargs=3, metavar=("RUN_ID", "ARCHIVE_SHA256", "GRAPH_SHA256"),
                       help="Filter using a replayed control and its verified graph")
    parser.add_argument("--commands", action="store_true", help="Print one nonzero command per JSON line")
    args = parser.parse_args(argv)
    try:
        space = store_space()
        selected, source = resolve(space, args)
        if args.commands:
            for command in space.commands(selected):
                print(json.dumps(row(command), separators=(",", ":")))
        else:
            print(json.dumps(describe(space, selected, source), indent=2))
    except (CheckError, OSError, KeyError, TypeError, IndexError, ValueError, AttributeError) as error:
        print("Cannot inspect delay space.", str(error)[:200], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
