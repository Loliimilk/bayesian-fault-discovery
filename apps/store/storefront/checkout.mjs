// One storage entry holds either editable quantities or an immutable request.
// A single write replaces the entire state before sending or clearing an order.
export const cartKey = "circuit-harbor-cart";

const identifier = (id) => typeof id === "string" && id.length <= 64 && /^[a-z0-9]+(-[a-z0-9]+)*$/.test(id);
const quantity = (n) => Number.isInteger(n) && n >= 1 && n <= 99;
const exact = (obj, fields) => obj && typeof obj === "object" && !Array.isArray(obj) &&
  Object.keys(obj).length === fields.length && fields.every((field) => Object.hasOwn(obj, field));

export function makeAttempt(city, cart, key) {
  const items = Object.keys(cart).sort().map((id) => ({ product_id: id, quantity: cart[id] }));
  if (!identifier(city) || !items.length || items.length > 80 ||
      items.some((item) => !identifier(item.product_id) || !quantity(item.quantity))) {
    throw new Error("Invalid cart");
  }
  return { key, body: JSON.stringify({ city_id: city, items }) };
}

export function restoreCart(raw) {
  const record = JSON.parse(raw ?? "{}");
  if (!record || typeof record !== "object" || Array.isArray(record)) throw new Error("Invalid cart");
  if (!Object.hasOwn(record, "key") && !Object.hasOwn(record, "body")) {
    return { cart: record, pending: null };
  }
  if (!exact(record, ["key", "body"]) || typeof record.body !== "string" ||
      typeof record.key !== "string" || !/^web-[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(record.key)) {
    throw new Error("Invalid checkout record");
  }
  const { city_id, items } = JSON.parse(record.body);
  const cart = Object.fromEntries(items.map((item) => [item.product_id, item.quantity]));
  if (makeAttempt(city_id, cart, record.key).body !== record.body) throw new Error("Invalid order");
  return { cart, city: city_id, pending: record };
}

function validReceipt(data) {
  return exact(data, ["order_id", "status", "currency", "subtotal_cents", "shipping_cents", "total_cents"]) &&
    identifier(data.order_id) && data.status === "confirmed" && data.currency === "USD" &&
    [data.subtotal_cents, data.shipping_cents, data.total_cents].every(Number.isSafeInteger) &&
    data.subtotal_cents > 0 && data.shipping_cents >= 0 &&
    data.subtotal_cents + data.shipping_cents === data.total_cents;
}

export function outcome(status, data) {
  if (status === 201 && validReceipt(data)) return { kind: "confirmed", receipt: data };
  const error = data?.error;
  const code = error?.code;
  if ((status === 409 && code === "insufficient_stock") ||
      (status === 404 && ["unknown_city", "unknown_product"].includes(code)) ||
      (status === 400 && code === "invalid_request") ||
      (error?.order_status === "failed" &&
        ((status === 503 && code === "dependency_unavailable") || (status === 504 && code === "dependency_timeout")))) {
    return { kind: "rejected", code };
  }
  return { kind: "unknown", code: status === 409 ? code : undefined };
}

export async function submit(attempt) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch("/api/orders", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": attempt.key },
      body: attempt.body,
      signal: controller.signal,
      redirect: "error",
    });
    return outcome(response.status, await response.json());
  } catch {
    // A connection failure can follow a committed payment. Never auto-retry.
    return { kind: "unknown" };
  } finally {
    clearTimeout(timer);
  }
}
