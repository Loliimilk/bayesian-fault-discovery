"""Exercise two trial boundaries with a simulated checkout in a fresh stack."""
from http.client import HTTPConnection
import json

from check_databases import require
from trial_state import isolated_trial
from trial_store import plan, save


def checkout(trial, key):
    host, port = trial.run("port", "gateway", "8080").decode().strip().split(":")
    require(host == "127.0.0.1" and 0 < int(port) <= 65535, "Unexpected Gateway binding")
    client = HTTPConnection(host, int(port), timeout=6)
    try:
        client.request("POST", "/api/orders", json.dumps(trial.manifest["checkout"]),
                       {"Content-Type": "application/json", "Idempotency-Key": key})
        with client.getresponse() as response:
            result = {"status": response.status, "body": json.load(response)}
            require(response.status == 201 and result["body"]["total_cents"] == 69999,
                    "Unexpected checkout result")
            return result
    finally:
        client.close()


def check_blockers(trial):
    # Exercise the real read path. These two transactions always roll back.
    cases = (
        ("inventory", "INSERT INTO public.product_ids VALUES ('foreign-item')", "Foreign rows"),
        ("order", """UPDATE public.orders SET status='checking', quote=NULL, authorization_id=NULL,
                     response=NULL, http_status=NULL WHERE status='confirmed'""", "Unresolved order"),
    )
    for owner, sql, reason in cases:
        with trial.locked() as queries:
            queries[owner](sql + "; SELECT 1;")
            try:
                plan(trial.read(queries), trial.expected, "restore", trial.keys, trial.manifest["checkout"])
            except RuntimeError as error:
                require(reason in str(error), "Unexpected rejection")
            else:
                raise RuntimeError("Unsafe state accepted")
    print("Blocked foreign data and an unfinished order. Both test edits rolled back.", flush=True)


def exercise(trial):
    key = trial.issue_key()
    receipt = checkout(trial, key)
    trial.run("restart", "--no-deps", "order")
    trial.run("start", "--wait", "--wait-timeout", "90", "order")
    replay = checkout(trial, key)
    save(trial.directory / "client.json", {"key": key, "original": receipt, "replay": replay})
    require(receipt == replay, "Restart lost the original order")
    trial.drain()
    print("Drained six services. Restart preserved the original receipt.", flush=True)

    # Preserve the trial snapshot before making any test-only edits.
    with trial.locked() as queries:
        state = trial.read(queries)
        audit, _ = plan(state, trial.expected, "inspect", trial.keys, trial.manifest["checkout"])
        require(audit["order"]["counts"]["confirmed"] == 1, "Missing order")
        save(trial.directory / "before-test-edits.json", state)
    check_blockers(trial)
    with trial.locked() as queries:
        require(trial.read(queries) == state, "Negative controls changed the trial")
        require(queries["inventory"]("""
            WITH removed AS (DELETE FROM public.stock WHERE (product_id, store_id) =
                (SELECT product_id, store_id FROM public.stock ORDER BY product_id, store_id LIMIT 1)
                RETURNING 1) SELECT count(*) FROM removed;
        """) == 1, "Expected one missing stock row")
        queries["inventory"]("COMMIT; SELECT 1;")
    first = trial.maintain("refill")
    second = trial.maintain("refill")
    require(first["changed"] == {"stock": 1} and not second["changed"], "Refill not idempotent")
    print("Two refills: one missing row inserted, then zero changes.", flush=True)

    with trial.locked() as queries:
        require(queries["inventory"]("""
            WITH changed AS (UPDATE public.stock SET quantity=quantity+1 WHERE (product_id, store_id) =
                (SELECT product_id, store_id FROM public.stock ORDER BY product_id, store_id LIMIT 1)
                RETURNING 1) SELECT count(*) FROM changed;
        """) == 1, "Expected one changed stock row")
        queries["inventory"]("COMMIT; SELECT 1;")
    restored = trial.maintain("restore")
    require(restored["changed"] == {"orders": 1, "authorizations": 1, "stock": 1},
            "Unexpected restore counts")
    print("Restored one quantity and cleared one matched pair. All five hashes verified.", flush=True)
    trial.start()
    trial.drain()
    repeated = trial.maintain("restore")
    require(not repeated["changed"] and repeated["hashes"] == restored["hashes"], "Unstable baseline")
    print("Second boundary: no changes, same five hashes and database identities.", flush=True)


if __name__ == "__main__":
    with isolated_trial() as stack:
        exercise(stack)
