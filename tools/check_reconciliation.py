"""Exercise the reconciliation gate in a disposable checkout stack."""
from check_databases import require
from check_service import fixtures, service_stack
from local_env import ROOT
from reconcile_orders import reconcile


def check(run):
    baseline = (ROOT / "tests/order_probe.py").read_bytes()
    probe = (ROOT / "tests/reconciliation_probe.py").read_bytes()
    expected = fixtures.digest(fixtures.generate()[0]["order"]["orders"])
    output = run("exec", "-T", "order", "python", "-B", "-", "baseline", expected, stdin=baseline)
    print(output.decode().strip(), flush=True)

    def fixture(owner, *args):
        return run("exec", "-T", owner, "python", "-B", "-", *args, stdin=probe).decode().strip()

    before = reconcile(run)
    require(not before["settled"] and before["order"]["counts"]["pending"] == 1, "Missed pending order")
    repaired = reconcile(run, apply=True, key="lost-reply")
    require(repaired["settled"] and repaired["recovery"] == {"recovered": 1}, "Lost reply unresolved")
    require(before["payment"] == repaired["payment"], "Payment changed during repair")
    require(repaired["order"]["counts"]["confirmed"] == 2, "Unexpected confirmation count")
    print("Lost reply recovered by key. Two confirmed orders, two unchanged authorizations.", flush=True)

    order_id = fixture("order", "prepare")
    absent = reconcile(run, apply=True)
    require(not absent["settled"] and absent["recovery"] == {"not_visible": 1}, "Missing decision accepted")
    require(absent["payment"] == repaired["payment"], "Recovery created an authorization")
    print("Recovered replay: 201. Separate missing decision: 404, still blocked.", flush=True)

    fixture("payment", "late-commit", order_id)
    late = reconcile(run, apply=True)
    require(late["settled"] and late["recovery"] == {"recovered": 1}, "Late decision unresolved")
    require(late["order"]["counts"]["confirmed"] == 3, "Late order missing")
    again = reconcile(run, apply=True)
    require(again == {**late, "recovery": {}}, "Repeat changed the settled journals")
    print("Late commit recovered. Three matching pairs. Second pass changed nothing.", flush=True)

    fixture("payment", "orphan", "order-orphan")
    orphan = reconcile(run, apply=True)
    require(not orphan["settled"] and orphan["reasons"] == ["journal_mismatch"], "Orphan accepted")
    require(orphan["order"] == late["order"] and orphan["payment"]["counts"]["authorized"] == 4,
            "Unexpected change after unmatched decision")
    print("Unmatched test authorization blocked the gate. No order invented.", flush=True)


if __name__ == "__main__":
    with service_stack("order") as (run, _):
        check(run)
