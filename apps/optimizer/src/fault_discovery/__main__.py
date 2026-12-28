"""Inspect the grid, plan a baseline or replay synthetic decisions offline."""
import argparse
import json
import sys

from .replay import describe, grid_plan, random_plan, replay_file


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--client-space", action="store_true", help="Inspect the full seeded delay grid")
    mode.add_argument("--plan-client-random", action="store_true", help="List a random search without replacement")
    mode.add_argument("--plan-client-grid", action="store_true", help="List the fixed grid traversal and prefix counts")
    mode.add_argument("--replay-client-bo", metavar="FILE", help="Verify a synthetic search JSON file")
    parser.add_argument("--budget", type=int, help="Positive fault budget for a grid or random plan")
    parser.add_argument("--random-seed", type=int, help="Unsigned 32-bit seed for --client-space or --plan-client-random")
    args = parser.parse_args(argv)
    if args.plan_client_grid:
        if args.budget is None or args.random_seed is not None:
            parser.error("--plan-client-grid requires --budget and does not accept a seed")
    elif args.client_space or args.plan_client_random:
        if args.budget is None or args.random_seed is None:
            parser.error("Supply both --budget and --random-seed")
    elif args.budget is not None or args.random_seed is not None:
        parser.error("Replay takes the budget and seed from the file")
    try:
        if args.plan_client_grid:
            report = grid_plan(args.budget)
        elif args.plan_client_random:
            report = random_plan(args.budget, args.random_seed)
        elif args.client_space:
            report = describe(args.budget, args.random_seed)
        else:
            report = replay_file(args.replay_client_bo)
        print(json.dumps(report, indent=2, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, ArithmeticError) as error:
        print("Verification stopped.", str(error)[:180], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
