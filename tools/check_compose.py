"""Exercise the two customer paths on one single-use Compose stack."""
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import secrets

from check_databases import require
from check_gateway import BROWSE, CHECKOUT
from check_service import service_stack
from check_stack import TARGETS
from local_env import DATABASES, ROOT
from reconcile_orders import reconcile
from trial_state import Trial
from trial_store import fixtures, save, verify


def listing(expected, city):
    """Build the public listing independently from the pinned input rows."""
    inventory = expected["inventory"]
    stores = {s["id"] for s in inventory["stores"] if s["city_id"] == city}
    prices = {p["product_id"]: p for p in expected["pricing"]["prices"]}
    units = dict.fromkeys(prices, 0)
    for row in inventory["stock"]:
        if row["store_id"] in stores:
            units[row["product_id"]] += row["quantity"]
    result = []
    for product in expected["catalog"]["products"]:
        item = {k: v for k, v in product.items() if k != "sort_order"}
        price = prices[item["id"]]
        result.append(dict(item, available_units=units[item["id"]], price_cents=price["price_cents"],
                           list_price_cents=price["list_price_cents"]))
    return result


def check_matrix(matrix, instances):
    require(set(matrix) == set(DATABASES), "Incomplete role matrix")
    for owner, row in matrix.items():
        require(row["instances"] == {owner: instances[owner]["1"]}, "Wrong database identity")
        require(row["denied"] == len(DATABASES) - 1
                and sorted(row["rejected_databases"]) == sorted(set(DATABASES) - {owner}),
                "Missing cross-owner rejection")


def access(stack, phase):
    source = (ROOT / "apps/store/db_probe.py").read_text(encoding="utf-8")
    matrix = {}
    for owner in DATABASES:
        # Run in the real service with its own single credential mount.
        matrix[owner] = json.loads(stack.run("exec", "-T", owner, "python", "-B", "-c", source,
                                             owner, stdin=json.dumps(DATABASES).encode()))
    save(stack.directory / f"access-{phase}.json", matrix)
    check_matrix(matrix, stack.instances)
    print(phase, "5 owner logins and 20 cross-owner rejections verified.", flush=True)


class Client:
    def __init__(self, stack, *, binding=None):
        if binding is None:
            binding = stack.run("port", "gateway", "8080").decode().strip()
        host, port = binding.split(":")
        require(host == "127.0.0.1" and 0 < int(port) <= 65535, "Unexpected Gateway port")
        self.address = host, int(port)
        self.directory = stack.directory
        self.body = stack.manifest["checkout"]
        self.expected = listing(stack.expected, self.body["city_id"])
        self.count = 0

    def request(self, name, status, key=None, body=None):
        self.count += 1
        method, path = ("GET", BROWSE) if key is None else ("POST", CHECKOUT)
        headers = {} if key is None else {"Content-Type": "application/json", "Idempotency-Key": key}
        data = None if key is None else json.dumps(self.body if body is None else body)
        event = {"method": method, "path": path, "key": key, "request": data}
        client = HTTPConnection(*self.address, timeout=8)
        try:
            client.request(method, path, data, headers)
            with client.getresponse() as response:
                event.update(status=response.status, headers=response.getheaders())
                event["body"] = response.read().decode("utf-8")
        except Exception as error:
            event["failure"] = type(error).__name__
            raise
        finally:
            client.close()
            save(self.directory / f"{self.count:02}-{name}.json", event)
        print(name, method, path, event["status"], flush=True)
        require(event["status"] == status, f"{name}: expected HTTP {status}")
        require(response.getheader("Cache-Control") == "no-store"
                and response.headers.get_content_type() == "application/json", "Unexpected HTTP headers")
        result = json.loads(event["body"])
        if status == 200:
            require(fixtures.encode(result) == fixtures.encode(self.expected), "Unexpected Seattle listing")
        if status == 201:
            check_receipt(result)
        return result


def check_receipt(receipt):
    require(isinstance(receipt.get("order_id"), str) and receipt["order_id"], "Missing order ID")
    expected = {"order_id": receipt["order_id"], "status": "confirmed", "currency": "USD",
                "subtotal_cents": 69999, "shipping_cents": 0, "total_cents": 69999}
    require(fixtures.encode(receipt) == fixtures.encode(expected), "Wrong receipt")


@contextmanager
def outage(stack, name):
    require(name in ("pricing", "payment"), "Unsupported dependency")
    stack.check(False)
    try:
        stack.run("stop", "--timeout", "30", name)
        running = stack.run("ps", "--services", "--status", "running").decode().split()
        require(set(running) == TARGETS - {name}, "Unexpected outage scope")
        yield
    finally:
        stack.run("start", "--wait", "--wait-timeout", "90", name)
        stack.check(False)


def unavailable(result, name, *, checkout):
    expected = {"code": "dependency_unavailable", "message": f"{name.title()} is unavailable."}
    if checkout and name == "pricing":
        expected["order_status"] = "failed"
    require(result == {"error": expected}, f"Unexpected {name} failure semantics")


def exercise(stack):
    access(stack, "before")
    client = Client(stack)
    key = stack.issue_key()
    original = client.request("original", 201, key)
    require(client.request("replay", 201, key) == original, "Replay changed receipt")
    conflict = client.request("conflict", 409, key, {**client.body, "city_id": "denver"})
    require(conflict["error"]["code"] == "idempotency_conflict", "Conflicting replay accepted")
    client.request("baseline", 200)

    receipts = {key: original}
    blocked = {}
    # Leave the unresolved negative case until last. This project is never reused.
    for name in ("pricing", "payment"):
        attempt = blocked[name] = stack.issue_key()
        with outage(stack, name):
            browse = client.request(name + "-browse", 503 if name == "pricing" else 200)
            if name == "pricing":
                unavailable(browse, name, checkout=False)
            error = client.request(name + "-checkout", 503, attempt)
            unavailable(error, name, checkout=True)
            require(client.request(name + "-prior", 201, key) == original, "Stored receipt unavailable")
        client.request(name + "-restored", 200)
        if name == "pricing":
            require(client.request("pricing-replay", 503, attempt) == error, "Failure changed on replay")
        else:
            reply = client.request("payment-replay", 409, attempt)
            require(reply["error"]["code"] == "in_progress", "Unresolved payment replayed")
        fresh = stack.issue_key()
        receipts[fresh] = client.request(name + "-fresh", 201, fresh)
        report = reconcile(stack.run)
        save(stack.directory / f"audit-{name}.json", report)
        pending = int(name == "payment")
        require(report["reasons"] == (["unresolved_orders"] if pending else [])
                and report["order"]["counts"] == {"confirmed": len(receipts), "pending": pending,
                                                   "checking": 0, "failed": 1}
                and report["payment"]["counts"] == {"authorized": len(receipts)},
                "Unexpected reconciliation outcome")
    access(stack, "after")
    stack.drain()
    with stack.locked() as queries:
        state = stack.read(queries)
        digest = save(stack.directory / "final-state.json", state)
        verify(state, stack.expected, stack.manifest, references_only=True)
        check_journals(state, receipts, blocked, client.body)
    return {"project": stack.project, "requests": client.count, "final_state_sha256": digest,
            "pending_payment_key": blocked["payment"], "eligible_for_reuse": False}


def check_journals(state, receipts, blocked, body):
    from journal_audit import order_summary, payment_summary

    orders = state["order"]["orders"]
    payments = state["payment"]["authorizations"]
    left, right = order_summary(orders), payment_summary(payments)
    require(left["digest"] == right["digest"] and left["counts"] == {
        "confirmed": 3, "pending": 1, "failed": 1, "checking": 0,
    } and right["counts"] == {"authorized": 3}, "Unexpected journal totals or unmatched decisions")
    rows = {r["idempotency_key"]: r for r in orders}
    require(set(rows) == set(receipts) | set(blocked.values()) and all(r["request"] == body for r in orders),
            "Foreign or missing order")
    for key, receipt in receipts.items():
        require(rows[key]["response"] == receipt, "Stored receipt differs from client result")
    failed = rows[blocked["pricing"]]
    require(failed["status"] == "failed" and failed["http_status"] == 503
            and rows[blocked["payment"]]["status"] == "pending", "Wrong unresolved order")
    unavailable(failed["response"], "pricing", checkout=True)


def main():
    directory = ROOT / "runs" / ("compose-" + secrets.token_hex(12))
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    print("Local evidence:", directory, flush=True)
    # A disposable negative test, separate from the reusable trial context.
    # Require the exact expected journal and its export before teardown.
    with service_stack("gateway", workspace=directory / "workspace") as (run, _):
        try:
            result = exercise(Trial(run, directory))
        finally:
            with (directory / "compose.log").open("xb") as log:
                log.write(run("logs", "--no-color", "--timestamps"))
    save(directory / "complete.json", result)
    print("Single-use check passed. The pending order was exported, never retried for payment.")


if __name__ == "__main__":
    main()
