# Finding failures across browsing and checkout

**Design proposal · `store-11-v1`.** This is the contract for the planned
testbed. The counts below follow from the proposed graph and delay grid.
All response times and failure counts in the example are synthetic.

[Request paths](#request-paths) · [Workload](#workload) · [Scoring](#scoring) · [Fault space](#fault-space) · [Search comparison](#search-comparison) · [Recovery](#recovery)

## Request paths

Suppose a customer can browse products but cannot place an order. Which
dependencies could explain that difference? The experiment exercises both
operations under the same intervention and records their outcomes separately.

![Service dependencies. Catalog and Order share Inventory and Pricing. Payment serves Order only. Five backends own five separate PostgreSQL instances.](architecture.svg)

Arrows point from caller to dependency. The graph contains seven HTTP
edges and five database edges. It excludes the external client, monitoring,
the experiment controller and the fault injector.

| Service | Responsibility | Exclusive PostgreSQL instance |
|---|---|---|
| `gateway` | Serve the storefront and route public requests | None |
| `catalog` | Read product descriptions, then fetch availability and prices in batches | `catalog-db` |
| `inventory` | Resolve cities, stores and availability by product ID | `inventory-db` |
| `pricing` | Return current and list prices in integer US cents | `pricing-db` |
| `order` | Validate the item, obtain a quote, coordinate authorization and record the order | `order-db` |
| `payment` | Simulate authorization and remember the outcome for each key | `payment-db` |

Each database has a separate process, pod, service address, volume and
credentials. Only its owner may query it. Services exchange product IDs
and API responses. There are no cross-database joins. The gateway holds
no database credentials. All components still share one Kind node, so
CPU, memory, storage and network contention can affect unrelated paths.

### Browse

`GET /api/products?city_id=seattle` goes through Gateway to Catalog.
Catalog reads product details and calls Inventory and Pricing once each
for the batch. The response includes availability and prices for 80
products. An unavailable dependency must surface as an error rather than
a zero price or an empty stock count. The city and store lists used by
the storefront also go through Catalog to Inventory.

### Checkout

`POST /api/orders` goes through Gateway to Order. The test client supplies
a known in-stock product ID, Seattle, a quantity of one and a unique
`Idempotency-Key`. No preceding browse request is required.

1. Order records the key and request fingerprint, checks Inventory and
   obtains a server-side price from Pricing.
2. Payment records a simulated authorization using the same key. No
   external processor, real card or personal information is involved.
3. Order commits the confirmed result before returning HTTP 201. Each
   service enforces key uniqueness in its own database. An identical
   replay returns the stored result once complete. A conflicting payload
   returns HTTP 409. An in-progress duplicate cannot authorize twice.

The benchmark disables client retries and stock depletion. A timeout may
leave a committed authorization or a pending order. Reconcile both stores
by key after traffic drains. Keep the original client outcome even if a
late write succeeds. Verify the initial state before the next trial.

## Workload

One k6 job runs two independent constant-arrival-rate scenarios. The
order stream continues if browsing fails. Requests go to Gateway, without
browser rendering, static assets or a preliminary city lookup.

| Operation | Requested starts/s | Duration | Planned starts | Expected status |
|---|---:|---:|---:|---:|
| Browse | 8 | 90 s | 720 | 200 |
| Checkout | 8 | 90 s | 720 | 201 |

These are proposed rates, subject to a no-fault capacity check. The total
is 1,440 scheduled calls. Count actual starts, completions and dropped
iterations per stream. Use a five-second timeout and disable redirects.
Identify events by run, operation and iteration. Generate the order key
from the same identity. Keep both data sets and the request mix fixed.

**Use one observation window for both operations.** For a fault trial,
let `a` be the first observation of all requested injections active together.
For a control, use the k6 setup timestamp plus 15 seconds. Include requests
that start in `[a + 5 s, a + 45 s)`. Expect 320 starts per operation.
Verify both streams cover the window and allow the last request through
`a + 50 s`. Check clocks, target identities and consecutive observations
throughout that interval. Separate confirmations at different times do
not establish joint exposure. Record sampling gaps and uncertainty.

## Scoring

Score each operation independently using its own window of starts.

| Symbol | Measurement |
|---|---|
| `A` | Requests started in the window |
| `F` | Confirmed failures, including an unexpected HTTP status, a recognized transport error or a missed deadline |
| `G` | Successful responses with the expected status and no transport error within 5,000 ms |
| `H` | Successful responses taking strictly more than 500 ms |
| `L` | Successful response time in ms at ascending rank `ceil(0.99 G)`, counting from one |

Require `A = F + G`. A confirmed timeout counts as a failure. A missing
terminal event, contradictory records, unexplained gaps or an empty window
leave the operation unscored. Retain the raw evidence and reason.

A valid operation breaches its SLO when **more than 1% of its starts fail**
or **more than 1% of its successes are slow**. Use the exact comparisons
`100 F > A` and `100 H > G`. Equality is allowed. The signed deviation is
`D = max(100 F / A, L / 500) - 1`. If every request fails, `D = 99` and
the successful-response percentile is undefined.

A trial requires two valid operation scores. Use the larger deviation
as the trial score. A positive value means at least one operation breached
its SLO. Record which operations breached. If one score is missing, keep
the other for diagnostics and withhold the trial from model fitting and
discovery counts. The started trial still consumes budget.

Report a delivery shortfall separately when an operation has fewer than
304 starts. If the shortfall is fully accounted for and the stream is
otherwise valid and nonempty, use the actual starts as the denominator.
Report sensitivity to these trials. A shortfall alone cannot establish
a breach. Controls have stricter admission requirements.

### Worked example

Consider a **150 ms** delay at Payment. Suppose the following outcomes
were recorded during one window.

| Operation | Starts | Failures | Successes over 500 ms | Successful p99 | Verdict |
|---|---:|---:|---:|---:|---|
| Browse | 320 | 0 | 0 | 240 ms | Pass |
| Checkout | 320 | 4 | 0 | 420 ms | Breach |

Checkout fails on 4/320 starts (1.25%). Pooling both streams would give
4/640 (0.625%) and hide the breach. The checkout deviation is 0.25, so
the trial score is 0.25. The requested delay, observed p99 and trial
score measure different things. Timing alone cannot establish a root cause.

## Fault space

Use a versioned target order for every vector, journal entry and model.

```text
gateway, catalog, inventory, pricing, order, payment,
catalog-db, inventory-db, pricing-db, order-db, payment-db
```

Each coordinate takes a delay of 0, 50, 150, 400, 800 or 1,500 ms.
Only one or two targets may receive a nonzero delay. The all-zero
vector is reserved for controls. A target means one named workload
with one selected pod. In particular, a database selector must never
match all five PostgreSQL pods.

| Intervention | Count |
|---|---:|
| One target | 11 x 5 = 55 |
| Two distinct targets | 55 unordered pairs x 25 dose combinations = 1,375 |
| All nonzero commands | **1,430** |

For `k` active targets and doses `d_i` in milliseconds, use equal weights
for the affected fraction and the root mean square of normalized doses.
The reference size `n` is always 11, including when a policy filters targets.

```text
cost(d) = 0.5 * (k / n) + 0.5 * sqrt(sum((d_i / 1500)^2) / n)
```

The Payment example costs approximately **0.060530**. The low-cost
threshold is the cost of one 1,500 ms delay, approximately **0.196210**.
Compare against the formula at full precision. All 55 single-target
commands and 825 pairs qualify. This dimensionless cost is fixed before
observing traffic. It does not measure customer impact or compute time.

## Search comparison

Give each method the same 1,430 candidates and budget `B` of nonzero trials.
Start each search with an empty history. Count a trial once its load starts,
even if injection or observation later fails. Keep attempts without a
discovery and report exclusions by method.

| Method | Choice among untried commands |
|---|---|
| Bayesian optimization | Use a seeded order until two usable observations exist. Update a Gaussian process on the transformed score `asinh(D)` after each usable trial. |
| [Random search](search.md#random-search-without-replacement) | Follow a seeded uniform permutation without replacement. |
| Grid search | Follow a deterministic traversal fixed before outcomes are known. |

The proposed model uses eleven normalized inputs and a Matérn 5/2 kernel
with a length scale per input. It first seeks a likely breach, then looks
for lower-cost breaches. Continue to budget unless safety requires a stop.
Report attempts to the first breach capped at B, the fraction of searches
with a breach by B, and the fraction with a breach at or below the cost limit.
A separate comparison against a frozen model can test whether updates help.

### Does the graph help?

Freeze the graph from configuration and verified no-fault traffic on both
routes. On the specified directed graph, normalized betweenness ranks
Order first (5/90), Catalog, Inventory and Pricing next (3/90 each), then
Payment (2/90). Gateway and the databases score zero.

An 80% centrality coverage rule with at least two targets and all boundary
ties retains four services and 170 commands. The filter excludes Payment,
Gateway and every database. A zero score does not imply a harmless target.
Test this filter separately against unrestricted Bayesian search at an
equal budget. With no repeated commands, this comparison requires `B <= 170`.
Keep all eleven coordinates and fill inactive ones with zero.
A smaller candidate set alone is no evidence of faster discovery.

## Recovery

Run a no-fault control before and after each search. Both operations must
be valid, meet their SLO and reach at least 304 starts each. Controls do
not spend search budget. A failed control prevents a comparative claim
from that search. Preserve the measurements and the reason.

After each trial, verify removal of owned injections, drain outstanding
requests, reconcile orders and authorizations, and restore the isolated
test data. Require stable pods, fresh telemetry and successful readiness
probes. One fast response cannot prove recovery under load. Stop if cleanup,
state or resource headroom is uncertain. Before any fault campaign,
qualify both streams on the full stack and record memory pressure, CPU
throttling, restarts and generator health.
