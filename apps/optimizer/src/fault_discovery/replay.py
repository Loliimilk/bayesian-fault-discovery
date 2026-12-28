"""Read-only search plans and replay of a synthetic two-route search."""
from collections import Counter
from hashlib import sha256
import json
from math import isclose, isfinite
from pathlib import Path

import numpy as np

from .client_capture import SLOTS
from .client_score import DEADLINE_MS, Window, score_trial
from .fault_space import DelaySpace, LEVELS_MS, MAX_ACTIVE, counts
from .gaussian_process import GPParameters
from .grid import BLOCK_SIZE, DOSES_MS, TRAVERSAL
from .search import ClientSearch, GridSearch, RandomSearch


ROOT = Path(__file__).resolve().parents[4]
FORMAT = "synthetic-search-v1"
REASONS = {
    "start": "Take the next untried command in seeded order until two observations are usable.",
    "first": "Maximize breach probability before the first observed breach.",
    "cap": "Maximize breach probability among commands within the cost cap.",
    "improve": "Maximize the expected reduction in the lowest observed breach cost.",
    "coverage": "Maximize latent variance because no cheaper command remains.",
}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "Duplicate JSON field")
        result[key] = value
    return result


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _active(command):
    return {name: ms for name, ms in zip(command.space.target_order, command.delays_ms, strict=True) if ms}


def _exact(value, expected, label):
    _require(_encode(value) == _encode(expected), f"Mismatch in {label}")


def reference():
    """Only local contract paths are trusted. Never open a path from the example."""
    fields = json.loads((ROOT / "contracts/run.schema.json").read_bytes())["properties"]
    graph = fields["graph"]["const"]
    raw = (ROOT / "tests/fixtures/store-11-v1.graph.json").read_bytes()
    _require(sha256(raw).hexdigest() == graph["sha256"], "Reference graph mismatch")
    registry = (ROOT / "contracts/targets.json").read_bytes()
    expected = fields["inputs_sha256"]["const"]["contracts/targets.json"]
    _require(sha256(registry).hexdigest() == expected, "Target registry mismatch")
    data = json.loads(registry)
    order = [t["name"] for t in data["targets"]]
    _exact(order, fields["target_order"]["const"], "registry order")
    _exact(data["profile"], fields["profile"]["const"], "profile")
    _exact(fields["delays_ms"]["items"]["enum"], LEVELS_MS, "delay levels")
    _exact(fields["delays_ms"]["maxContains"], MAX_ACTIVE, "support size")
    return DelaySpace(data["profile"], tuple(order)), graph


def _describe(space, graph, search):
    return dict(profile=space.profile, graph=graph, target_order=space.target_order,
                levels_ms=LEVELS_MS, counts=counts(len(space.target_order)),
                cost_cap=space.cost_cap, within_cap=sum(c.within_cap for c in search.order),
                budget=search.budget,
                order_sha256=sha256(_encode([c.command_id for c in search.order])).hexdigest(),
                first_command=search.order[0].command_id, first_delays_ms=_active(search.order[0]))


def describe(budget, seed):
    space, graph = reference()
    search = ClientSearch(GPParameters(space), budget=budget, seed=seed)
    return dict(seed=search.seed, generator="PCG64", **_describe(space, graph, search))


def _steps(search):
    return [
        dict(position=i, command_id=c.command_id, delays_ms=c.delays_ms,
             active_delays_ms=_active(c), cost=c.cost, within_cap=c.within_cap)
        for i, c in enumerate(search.order[:search.budget], 1)
    ]


def random_plan(budget, seed):
    """List a fixed prefix without recording outcomes or spending attempts."""
    space, graph = reference()
    search = RandomSearch(space, budget=budget, seed=seed)
    return dict(format="random-plan-v1", plan_only=True, policy="random", numpy=np.__version__,
                seed=search.seed, generator="PCG64", steps=_steps(search), **_describe(space, graph, search))


def _prefixes(space, steps):
    """Count commands for costs, and individual active coordinates for targets and doses."""
    targets = dict.fromkeys(space.target_order, 0)
    doses = dict.fromkeys(LEVELS_MS[1:], 0)
    costs = Counter()
    singles = within_cap = 0
    for step in steps:
        n = step["position"]
        active = step["active_delays_ms"]
        singles += len(active) == 1
        within_cap += step["within_cap"]
        costs[step["cost"]] += 1
        for target, ms in active.items():
            targets[target] += 1
            doses[ms] += 1
        if n in (1, 5, 6, 13, len(steps)) or n % BLOCK_SIZE == 0:
            yield dict(size=n, singles=singles, pairs=n - singles, within_cap=within_cap,
                       by_target=targets.copy(), by_delay_ms=doses.copy(),
                       by_cost=[dict(cost=c, count=costs[c]) for c in sorted(costs)])


def grid_plan(budget):
    """Describe the deterministic prefix, including its exposure to different costs."""
    space, graph = reference()
    search = GridSearch(space, budget=budget)
    steps = _steps(search)
    return dict(format="grid-plan-v1", plan_only=True, policy="grid", traversal=TRAVERSAL,
                dose_order_ms=DOSES_MS, block_size=BLOCK_SIZE, steps=steps,
                prefixes=list(_prefixes(space, steps)), **_describe(space, graph, search))


def _search(config):
    space, graph = reference()
    grid = {c.command_id: c for c in space.commands()}
    params = GPParameters(space, config["lengths"], config["noise_variance"],
                          {grid[k]: v for k, v in config["overrides"].items()})
    search = ClientSearch(params, budget=config["budget"], seed=config["seed"])
    indices = {key: i for i, key in enumerate(grid)}
    expected = dict(profile=space.profile, target_order=space.target_order, graph=graph,
                    budget=search.budget, seed=search.seed, generator="PCG64",
                    lengths=params.lengths, noise_variance=params.noise_variance,
                    overrides={c.command_id: v for c, v in params.overrides.items()},
                    order=[indices[c.command_id] for c in search.order])
    _exact(config, expected, "configuration or seeded permutation")
    return search


def _window(row):
    """Expand a bounded histogram of synthetic successful response times."""
    _require(set(row) == {"A", "F", "success_ms"}, "Unexpected operation fields")
    starts, failures = row["A"], row["F"]
    _require(type(starts) is int and type(failures) is int and 0 <= failures <= starts <= SLOTS,
             "Invalid operation counts")
    bins = row["success_ms"]
    _require(isinstance(bins, list) and len(bins) <= starts, "Invalid latency bins")
    times = []
    for ms, count in bins:
        _require(type(ms) is int and 0 <= ms <= DEADLINE_MS and type(count) is int
                 and 0 < count <= starts - failures - len(times), "Invalid latency bin")
        times.extend([ms] * count)
    _require(len(times) + failures == starts, "Unaccounted starts")
    return Window(starts, failures, tuple(times), None)


def _ranked(candidate):
    if candidate is None:
        return None
    p = candidate.prediction
    return dict(command_id=p.command.command_id, mean=p.mean, latent_variance=p.latent_variance,
                predictive_variance=p.predictive_variance, z=p.z, probability=p.probability,
                score=candidate.score, sort_key=candidate.sort_key)


def decision_snapshot(pick):
    if pick is None:
        return None
    return dict(phase=pick.phase, training=list(pick.training), remaining=pick.remaining,
                eligible=pick.eligible, ties=pick.ties, best_cost=pick.best_cost,
                selected=_ranked(pick.selected), shadow=_ranked(pick.shadow),
                frozen=pick.frozen.command_id if pick.frozen else None)


def verify_decision(saved, actual):
    if actual is None:
        _exact(saved, None, "control decision")
        return
    _require(isinstance(saved, dict) and saved.keys() == actual.keys(), "Invalid decision fields")
    for field, expected in actual.items():
        value = saved[field]
        if field not in ("selected", "shadow") or expected is None:
            _exact(value, expected, field)
            continue
        _require(isinstance(value, dict) and value.keys() == expected.keys(), "Invalid forecast fields")
        for key, target in expected.items():
            if key == "command_id":
                _exact(value[key], target, field + " command")
            else:
                number = value[key]
                _require(type(number) in (int, float) and isfinite(number)
                         and isclose(number, target, rel_tol=1e-10, abs_tol=1e-12),
                         f"Mismatch in {field} forecast: {key}")


def replay(data):
    """Compute each choice before reading its own response. Never submit a trial."""
    _require(set(data) == {"format", "config", "inputs_sha256", "steps", "summary"}
             and data["format"] == FORMAT, "Expected a synthetic search")
    search = _search(data["config"])
    steps = data["steps"]
    _require(isinstance(steps, list) and len(steps) == search.budget + 2, "Incomplete series")
    controls, history, results = {}, [], []
    roles = ["opening"] + ["fault"] * search.budget + ["closing"]
    for index, (role, step) in enumerate(zip(roles, steps, strict=True)):
        pick = search.suggest() if role == "fault" else None
        command = pick.command if pick else search.params.space.control
        decision = decision_snapshot(pick)
        run_id = f"fault-{index:03d}" if pick else role
        _require(set(step) == {"run_id", "role", "command_id", "delays_ms", "cost", "decision",
                               "window_ms", "operations", "expected"}, "Invalid step fields")
        _exact([step["run_id"], step["role"], step["command_id"], step["delays_ms"], step["cost"]],
               [run_id, role, command.command_id, command.delays_ms, command.cost], "command or cost")
        verify_decision(step["decision"], decision)
        _exact(step["window_ms"], [5000, 45000], "window relative to the anchor")
        ops = step["operations"]
        _require(set(ops) == {"browse", "checkout"}, "Expected both client operations")
        score = score_trial(browse=_window(ops["browse"]), checkout=_window(ops["checkout"]))
        if pick:
            _require(score["D"] is not None, "Unusable fault requires review")
            search.observe(command, score["D"], run_id=run_id)
        else:
            controls[role] = score["control_client_pass"]
            _require(role != "opening" or controls[role], "Opening control failed")
        outcome = dict(D=score["D"], K=score["K"], spent=len(search.attempts),
                       debit=int(pick is not None), control_pass=controls.get(role))
        _exact(step["expected"], outcome, "score or budget")
        routes = {name: {key: row[key] for key in ("A", "F", "H", "L_ms", "D_op", "K")}
                  for name, row in score["operations"].items()}
        results.append(dict(run_id=run_id, history=history.copy(), command_id=command.command_id,
                            delays_ms=list(command.delays_ms), active_delays_ms=_active(command),
                            cost=command.cost, operations=routes,
                            phase=pick.phase if pick else role, decision=decision,
                            reason=REASONS[pick.phase] if pick else "Check both routes without delay.",
                            outcome=outcome))
        if pick:
            history.append(run_id)

    # Bind even non-dominant counters. Expected decisions and floats are checked separately.
    inputs = [data["config"], [[s["window_ms"], s["operations"]] for s in steps]]
    _exact(data["inputs_sha256"], sha256(_encode(inputs)).hexdigest(), "input digest")
    _require(search.suggest() is None, "Unspent budget")
    summary = dict(controls=controls, spent=len(search.attempts), usable=len(search.observations),
                   breaches=sum(o.deviation > 0 for o in search.observations),
                   comparison_eligible=all(controls.values()))
    _exact(data["summary"], summary, "summary")
    return dict(format=FORMAT, synthetic_only=True, steps=results, summary=summary)


def replay_file(path):
    return replay(json.loads(Path(path).read_bytes(), object_pairs_hook=_unique))
