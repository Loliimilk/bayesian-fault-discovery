import assert from "node:assert/strict";
import test from "node:test";
import { makeAttempt, outcome, restoreCart, submit } from "../apps/store/storefront/checkout.mjs";

const key = "web-12345678-1234-4567-89ab-123456789abc";
const cart = { "summit-x": 2 };
const receipt = {
  order_id: "order-42", status: "confirmed", currency: "USD",
  subtotal_cents: 139998, shipping_cents: 0, total_cents: 139998,
};

test("a pending record keeps the key and exact order across reloads", () => {
  const values = { "summit-x": 2, "summit-mini": 1 };
  const pending = makeAttempt("seattle", values, key);
  assert.deepEqual(JSON.parse(pending.body), {
    city_id: "seattle",
    items: [{ product_id: "summit-mini", quantity: 1 }, { product_id: "summit-x", quantity: 2 }],
  });
  assert.deepEqual(restoreCart(JSON.stringify(pending)), { cart: values, city: "seattle", pending });
  assert.deepEqual(restoreCart(JSON.stringify(cart)), { cart, pending: null });
});

test("incomplete attempts and invalid quantities cannot start another checkout", () => {
  const pending = makeAttempt("seattle", cart, key);
  for (const bad of [{ key }, { ...pending, key: "" }, { ...pending, body: "{}" }, { body: pending.body }]) {
    assert.throws(() => restoreCart(JSON.stringify(bad)));
  }
  for (const n of [0, -1, 100, true, 1.1]) assert.throws(() => makeAttempt("seattle", { phone: n }, key));
  assert.throws(() => makeAttempt("seattle", {}, key));
});

test("only a matching status and complete USD receipt confirm an order", () => {
  assert.deepEqual(outcome(201, receipt), { kind: "confirmed", receipt });
  assert.equal(outcome(200, receipt).kind, "unknown");
  for (const change of [{ order_id: "" }, { currency: "EUR" }, { status: "pending" }, { total_cents: 1 },
    { shipping_cents: -1 }, { subtotal_cents: "139998" }, { order_id: "not an ID" }, { extra: 1 }]) {
    assert.equal(outcome(201, { ...receipt, ...change }).kind, "unknown");
  }
});

test("pre-authorization failures are distinct from uncertain outcomes", () => {
  for (const [status, code] of [[503, "dependency_unavailable"], [504, "dependency_timeout"]]) {
    assert.equal(outcome(status, { error: { code } }).kind, "unknown");
    assert.equal(outcome(status, { error: { code, order_status: "failed" } }).kind, "rejected");
  }
  assert.equal(outcome(409, { error: { code: "insufficient_stock" } }).kind, "rejected");
  for (const code of ["in_progress", "idempotency_conflict"]) {
    assert.equal(outcome(409, { error: { code } }).kind, "unknown");
  }
});

test("losing the reply never automatically repeats a POST", async (t) => {
  const attempt = makeAttempt("seattle", cart, key);
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, options) => {
    calls.push([path, options.method, options.headers["Idempotency-Key"], options.body]);
    if (calls.length === 1) throw new TypeError("Connection lost");
    return Response.json(receipt, { status: 201 });
  });
  assert.equal((await submit(attempt)).kind, "unknown");
  assert.deepEqual(calls, [["/api/orders", "POST", key, attempt.body]]);
  assert.equal((await submit(restoreCart(JSON.stringify(attempt)).pending)).kind, "confirmed");
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[0], calls[1]);
});
