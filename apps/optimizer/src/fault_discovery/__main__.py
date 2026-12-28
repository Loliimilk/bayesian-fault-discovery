"""Inspect the search space or replay synthetic decisions without a cluster."""
import argparse
import json
import sys

from .replay import describe, replay_file


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--client-space", action="store_true", help="Inspect the full seeded delay grid")
    mode.add_argument("--replay-client-bo", metavar="FILE", help="Verify a synthetic search JSON file")
    parser.add_argument("--budget", type=int, help="Positive fault budget for --client-space")
    parser.add_argument("--random-seed", type=int, help="Unsigned 32-bit seed for --client-space")
    args = parser.parse_args(argv)
    if args.client_space:
        if args.budget is None or args.random_seed is None:
            parser.error("--client-space requires --budget and --random-seed")
    elif args.budget is not None or args.random_seed is not None:
        parser.error("Replay takes the budget and seed from the file")
    try:
        report = (describe(args.budget, args.random_seed) if args.client_space
                  else replay_file(args.replay_client_bo))
        print(json.dumps(report, indent=2, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, ArithmeticError) as error:
        print("Verification stopped.", str(error)[:180], file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
