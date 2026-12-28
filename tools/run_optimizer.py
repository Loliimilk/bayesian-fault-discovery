"""Launch a qualified Kind control or Bayesian campaign with isolated optimizer Jobs."""
import argparse
import json
import subprocess
import sys
from uuid import uuid4

from bootstrap_kind import NAMESPACE, CheckError
from fault_discovery import worker
from fault_discovery.gaussian_process import GPParameters
from fault_discovery.search import ClientSearch
import optimizer_job
import search_campaign


def review(report):
    print(json.dumps(report, indent=2), file=sys.stderr)
    print("Enter the approved plan SHA-256 to proceed with this fault.", file=sys.stderr, flush=True)
    return input().strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--client-control", action="store_true")
    mode.add_argument("--client-bo", action="store_true")
    parser.add_argument("--random-seed", type=int, required=True)
    parser.add_argument("--budget", type=int)
    parser.add_argument("--preview", action="store_true", help="Render the first calculation only")
    parser.add_argument("--context")
    parser.add_argument("--opt-in", choices=[NAMESPACE])
    parser.add_argument("--confirm", choices=["create-and-restore-test-orders"])
    args = parser.parse_args(argv)
    if not 0 <= args.random_seed < 2**32 or args.client_bo != (args.budget is not None):
        parser.error("Use an unsigned 32-bit seed and supply a budget only for Bayesian search")
    live = (args.context, args.opt_in, args.confirm)
    if (args.preview and any(live)) or (not args.preview and not all(live)):
        parser.error("Use --preview alone or supply --context, --opt-in and --confirm for a live run")
    try:
        params = GPParameters(worker.reference()[0])
        if args.preview:
            search = ClientSearch(params, budget=args.budget, seed=args.random_seed) if args.client_bo else None
            mode = "client-bo" if search else "client-control"
            data = worker.request(search, str(uuid4()), mode)
            docs = optimizer_job.manifests(data, "bfd-optimizer:" + "0"*40)
            print(json.dumps({"preview_only": True, "documents": docs}, indent=2))
            return 0
        options = dict(optimizer=optimizer_job.Optimizer(), seed=args.random_seed,
                       opt_in=args.opt_in, confirm=args.confirm)
        if args.client_control:
            result = search_campaign.run_control(args.context, **options)
            passed = result["control_pass"] is True and result["review_required"] is False
        else:
            result = search_campaign.run(args.context, params, budget=args.budget, review=review, **options)
            passed = result["comparison_eligible"]
        print(json.dumps(result, indent=2))
        return 0 if passed else 1
    except (CheckError, EOFError, OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as error:
        print("Optimizer stopped. Inspect the retained records before any further trial.",
              str(error) if isinstance(error, CheckError) else type(error).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
