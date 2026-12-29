"""Deterministic block orders, seeds and candidate sets. No lab operations."""
from collections import Counter
from hashlib import sha256
import json
from math import factorial

import numpy as np

from bootstrap_kind import require
import rank_targets
import record_run as rr
from fault_discovery import worker
from fault_discovery.fault_space import counts
from fault_discovery.gaussian_process import GPParameters
from fault_discovery.grid import TRAVERSAL
from fault_discovery.search import ClientSearch, FrozenSearch, GridSearch, RandomSearch


STUDIES = {"methods": ("bo", "random", "grid"),
           "graph": ("bo", "filtered"),
           "adaptation": ("bo", "frozen")}
STREAMS = {"methods": 1, "graph": 2, "adaptation": 3}
CONTROLLERS = ("comparison_plan", "run_comparison", "search_campaign", "optimizer_job", "run_optimizer")


def _orders(study, blocks, master):
    """Shuffle labels once per cycle, then rotate and reverse for position balance."""
    rng = np.random.Generator(np.random.PCG64(np.random.SeedSequence([master, STREAMS[study], 0])))
    methods = STUDIES[study]
    emitted = 0
    while emitted < blocks:
        base = tuple(methods[i] for i in rng.permutation(len(methods)))
        for direction in ((base, base[::-1]) if len(base) == 3 else (base,)):
            for i in range(len(base)):
                yield direction[i:] + direction[:i]
                emitted += 1
                if emitted == blocks:
                    return


def _coverage(space, targets, roles):
    commands = tuple(space.commands(targets))
    kinds = Counter()
    for command in commands:
        active = [roles[name] for name, ms in zip(space.target_order, command.delays_ms) if ms]
        kinds["+".join(sorted(active))] += 1
    categories = ("http", "postgresql", "http+http", "http+postgresql", "postgresql+postgresql")
    return dict(targets=targets, **counts(len(targets)), within_cap=sum(c.within_cap for c in commands),
                by_target_type={name: kinds[name] for name in categories})


def _graph(space, control):
    graph, source = rank_targets.control(*control) if control else rank_targets.reference()
    ranking = rank_targets.rank(graph, source)
    require(ranking["profile"] == space.profile and tuple(ranking["full_targets"]) == space.target_order,
            "Graph registry mismatch")
    selected = space.selection(ranking["filter"]["selected"])
    require(len(selected) == 4, "Expected four retained targets for this store graph")
    registry = json.loads((rr.ROOT / "contracts/targets.json").read_bytes())
    roles = {t["name"]: t["role"] for t in registry["targets"]}
    return dict(ranking=ranking, full=_coverage(space, space.target_order, roles),
                filtered=_coverage(space, selected, roles))


def schedule(study, *, blocks, budget, master_seed, control=None):
    """H1 and H2 share searches. Graph and adaptation each have separate paired searches."""
    require(study in STUDIES and type(blocks) is int and blocks > 0, "Choose a study and positive block count")
    require(type(master_seed) is int and 0 <= master_seed < 2**32, "Expected an unsigned 32-bit master seed")
    require(not control or study == "graph", "A graph control belongs only to the graph study")
    space, _ = worker.reference()
    total = counts(len(space.target_order))["total"]
    graph = _graph(space, control) if study == "graph" else None
    limit = graph["filtered"]["total"] if graph else total - 1
    require(type(budget) is int and 1 <= budget <= limit, f"Expected a fault budget between 1 and {limit}")
    require(study != "adaptation" or budget >= 4, "An updated choice requires at least four attempts")

    methods = STUDIES[study]
    seen = set()
    rows = []
    for block, order in enumerate(_orders(study, blocks, master_seed), 1):
        # Assign streams by method identity before using the execution order.
        streams = len(methods) if study == "methods" else 1
        seeds = np.random.SeedSequence([master_seed, STREAMS[study], block]).generate_state(streams).tolist()
        require(len(set(seeds)) == streams and not seen.intersection(seeds), "Seed collision in schedule")
        seen.update(seeds)
        for position, arm in enumerate(order, 1):
            seed = seeds[methods.index(arm)] if streams > 1 else seeds[0]
            targets = graph["filtered"]["targets"] if arm == "filtered" else space.target_order
            rows.append(dict(block=block, position=position, arm=arm, seed=seed,
                             policy_seed=None if arm == "grid" else seed, targets=targets,
                             candidates=counts(len(targets))["total"]))

    positions = {m: [sum(r["arm"] == m and r["position"] == p for r in rows)
                     for p in range(1, len(methods) + 1)] for m in methods}
    params = GPParameters(space)
    controller_hashes = {name: sha256((rr.ROOT / "tools" / (name + ".py")).read_bytes()).hexdigest()
                         for name in CONTROLLERS}
    return dict(schema="comparison-v1", study=study, profile=space.profile,
                blocks=blocks, budget=budget, master_seed=master_seed, numpy=np.__version__,
                optimizer_sha256=worker.build_id(), grid=TRAVERSAL, control_graph=graph,
                controller_sha256=rr.digest(controller_hashes),
                lengths=params.lengths, noise_variance=params.noise_variance,
                positions=positions, complete_order_cycles=blocks % factorial(len(methods)) == 0,
                planned=dict(searches=len(rows), faults=len(rows)*budget, controls=2*len(rows),
                             trials=len(rows)*(budget+2)), rows=rows)


def fresh_search(plan, row):
    space, _ = worker.reference()
    options = dict(budget=plan["budget"])
    if row["arm"] == "grid":
        return GridSearch(space, **options)
    options.update(seed=row["policy_seed"], targets=row["targets"])
    if row["arm"] == "random":
        return RandomSearch(space, **options)
    require(row["arm"] in ("bo", "filtered", "frozen"), "Unknown search arm")
    params = GPParameters(space, plan["lengths"], plan["noise_variance"])
    policy = FrozenSearch if row["arm"] == "frozen" else ClientSearch
    return policy(params, **options)
