"""One pure optimizer calculation. No cluster client or database access."""
import argparse
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import platform
import sys

from .fault_space import DelayCommand
from .gaussian_process import GPParameters
from .replay import ROOT, decision_snapshot, reference, verify_decision
from .search import ClientSearch, FrozenSearch, GridSearch, RandomSearch


PROTOCOL = "optimizer-v2"
MAX_RESULT = 4096
MODES = {ClientSearch: "client-bo", FrozenSearch: "client-frozen",
         GridSearch: "client-grid", RandomSearch: "client-random"}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return sha256(encode(value)).hexdigest()


def build_id():
    """Bind the host to the exact code, data contracts and locked numerical stack."""
    package = ROOT / "apps/optimizer"
    lock = package / "requirements.lock"
    pins = lock.read_text(encoding="utf-8").splitlines()
    for name in ("numpy", "scipy"):
        if not any(line.startswith(f"{name}=={version(name)} ") for line in pins):
            raise ValueError("Numerical package differs from the lock file")
    paths = [lock, ROOT / "contracts/targets.json", ROOT / "contracts/run.schema.json",
             ROOT / "tests/fixtures/store-11-v1.graph.json", ROOT / "examples/search.json",
             *(package / "src/fault_discovery").glob("*.py")]
    return digest({p.relative_to(ROOT).as_posix(): sha256(p.read_bytes()).hexdigest() for p in paths})


def request(search, task_id, mode):
    base = dict(protocol=PROTOCOL, mode=mode, task_id=task_id, build=build_id())
    if mode == "client-control":
        return base
    if mode != MODES.get(type(search)) or any(a.review_required for a in search.attempts):
        raise ValueError("Invalid optimizer request or unresolved trial")
    base.update(budget=search.budget, targets=search.targets,
                history=[[a.decision.command.command_id, a.observation.deviation if a.observation else None]
                         for a in search.attempts])
    if isinstance(search, GridSearch):
        return base
    base["seed"] = search.seed
    if isinstance(search, RandomSearch):
        return base
    params = search.params
    return dict(base, lengths=params.lengths,
                noise_variance=params.noise_variance,
                overrides={c.command_id: v for c, v in params.overrides.items()})


def _snapshot(pick):
    snapshot = decision_snapshot(pick)
    if snapshot is not None:
        # The host retains all indices. Bound the reply even for a long history.
        snapshot["training"] = digest(snapshot["training"])
    return snapshot


def calculate(data, mode):
    if data["protocol"] != PROTOCOL or data["mode"] != mode or data["build"] != build_id():
        raise ValueError("Incompatible optimizer request")
    space, _ = reference()
    pick = None
    if mode in MODES.values():
        grid = {c.command_id: c for c in space.commands()}
        if mode == "client-grid":
            if "seed" in data or tuple(data["targets"]) != space.target_order:
                raise ValueError("Grid requires the full registry and no policy seed")
            search = GridSearch(space, budget=data["budget"])
        elif mode == "client-random":
            search = RandomSearch(space, seed=data["seed"], budget=data["budget"], targets=data["targets"])
        else:
            params = GPParameters(space, data["lengths"], data["noise_variance"],
                                  {grid[k]: v for k, v in data["overrides"].items()})
            policy = FrozenSearch if mode == "client-frozen" else ClientSearch
            search = policy(params, seed=data["seed"], budget=data["budget"], targets=data["targets"])
        if len(data["history"]) >= search.budget:
            raise ValueError("Budget exhausted")
        for i, (command_id, deviation) in enumerate(data["history"]):
            if search.suggest().command.command_id != command_id:
                raise ValueError("History does not match the policy")
            search.observe(grid[command_id], deviation, run_id=str(i))
        if encode(data) != encode(request(search, data["task_id"], mode)):
            raise ValueError("Request differs from the reconstructed policy")
        pick = search.suggest()
    elif mode != "client-control" or set(data) != {"protocol", "mode", "task_id", "build"}:
        raise ValueError("A control cannot carry search inputs")
    command = pick.command if pick else space.control
    result = dict(request_sha256=digest(data), build=data["build"], delays_ms=list(command.delays_ms),
                  decision=_snapshot(pick))
    raw = encode(dict(result=result, sha256=digest(result)))
    if len(raw) > MAX_RESULT:
        raise ValueError("Decision exceeds the termination message limit")
    return raw


def verify(raw, data, pick, space):
    """Require canonical bytes, request binding and agreement with an independent host fit."""
    if len(raw) > MAX_RESULT:
        raise ValueError("Oversized decision")
    envelope = json.loads(raw)
    result = envelope["result"]
    if (raw != encode(dict(result=result, sha256=digest(result)))
            or result["request_sha256"] != digest(data) or result["build"] != data["build"]
            or data["build"] != build_id() or data["protocol"] != PROTOCOL
            or data["mode"] not in (MODES.values() if pick else ("client-control",))):
        raise ValueError("Invalid optimizer export or build")
    command = DelayCommand(space, tuple(result["delays_ms"]))
    if command != (pick.command if pick else space.control):
        raise ValueError("Optimizer command mismatch")
    verify_decision(result["decision"], _snapshot(pick))
    return command


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", choices=("client-control", *MODES.values()))
    parser.add_argument("--job", action="store_true")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12) or platform.system() != "Linux" or platform.machine() != "x86_64":
        raise ValueError("Expected the pinned Linux amd64 Python 3.12 worker")
    raw = Path("/input/request.json").read_bytes() if args.job else sys.stdin.buffer.read()
    output = calculate(json.loads(raw), args.mode)
    if args.job:
        Path("/dev/termination-log").write_bytes(output)
    else:
        sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
