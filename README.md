# Omnichannel Inventory Engine

A service that reserves stock, takes payment and picks fulfilment nodes for a
retailer selling online from 5 warehouses and 200 stores, without ever
selling the same unit twice.

---

## The problem

During a 10-minute flash sale on 50 scarce products, a fashion retailer:

- **oversold** 1,800 units,
- **split** many orders into three or four shipments, and
- left stock **locked by abandoned carts** for hours.

The engine has to:

1. **Reserve** a cart's items for 5 minutes, and return them to stock on its own when the hold expires.
2. **Check out** in steps (confirm reservation, charge payment, allocate, confirm order) and undo exactly what was done if any step fails.
3. **Treat a payment timeout as "unknown"**, not as success or failure, because the card may or may not have been charged.
4. **Pick fulfilment nodes** that give the fewest shipments first, then the shortest distance, without touching each store's safety stock.
5. **Accept an `Idempotency-Key` on every write**, so a retried request returns the original result and never creates a second order.
6. **Run on two replicas**, either of which can be killed with `kill -9` mid-checkout.

---

## Results

All checks from the brief's Definition of Done pass. They were measured with the
harness in this repo on a laptop (Docker Desktop, Windows):

| Check (from the brief) | Result |
|---|---|
| 5,000 concurrent checkouts across 50 SKUs (~1,200 units): `sold + reserved + available = initial` for every SKU and node | **Pass.** 1,245 of 1,245 sellable units sold, zero oversell |
| No node falls below safety stock; no order allocated to a node without stock | **Pass.** The 216 units of safety stock were untouched |
| 500 random idempotency keys replayed: identical responses, no new orders | **Pass.** 500/500 byte-identical, order count unchanged |
| One replica killed with `kill -9` mid-run: reserved stock back to 0 within 6 minutes | **Pass.** Drained in 302 s; 80 in-flight orders finished by the other replica |
| Split-shipment rate strictly below the greedy baseline | **Pass.** 60.9% vs 97.2% for greedy (2,000 orders) |

More detail from the same runs:

| | |
|---|---|
| Flash sale outcome | 480 confirmed, 94 declined, 29 payment unknown (all later resolved), 4,397 out of stock, 0 errors |
| Throughput / latency (200 concurrent clients) | ~156 checkouts/s, p50 1.1 s, p95 2.0 s |
| Allocator | 1.62 shipments per order vs 3.26 for greedy; 23.3 km vs 26.3 km; p99 1.3 ms per order |
| Automated tests | 373 (unit + integration against real Postgres), run in CI on every push |

---

## Quick start

**You need:** Docker with Docker Compose. Python 3.11 only for the tests and the harness.
Commands below are written for bash; on Windows, Git Bash works as-is.

```bash
docker compose up -d --build
```

This starts Postgres, a mock payment provider, two app replicas (`app1`, `app2`)
and nginx in front of them on **http://localhost:8080**.

Load the sample data and place an order:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt && pip install -e .

python -m harness.seed

curl -X POST localhost:8080/checkout \
  -H "Idempotency-Key: demo-1" -H "Content-Type: application/json" \
  -d '{"lines":[{"sku":"SKU01","qty":1}],"ship_to":{"lat":12.97,"lon":77.59}}'
```

Run the tests (needs the stack running, for Postgres):

```bash
pytest tests -q
```

### API

| Method | Path | What it does |
|---|---|---|
| `POST` | `/reservations` | Holds a cart for 5 minutes. `201`, or `409 OUT_OF_STOCK` |
| `POST` | `/checkout` | Checks out a `reservation_id`, or reserves and checks out `lines` in one call. `201 CONFIRMED`, `402 PAYMENT_DECLINED`, `202 PAYMENT_UNKNOWN`, `409 OUT_OF_STOCK` |
| `GET` | `/orders/{id}` | Current order state (poll this after a `202`) |
| `GET` | `/orders/{id}/allocation/explain` | Why each node was chosen or rejected, plus what greedy would have done |
| `GET` | `/reservations/{id}`, `/stock/{sku}` | Inspect holds and stock levels |
| `GET` | `/healthz` | Health check; shows which replica answered |

Both `POST` endpoints require an `Idempotency-Key` header.

### Reproducing the results

Each script lives in `harness/`, separate from the application code, and exits
with a non-zero status if its check fails.

```bash
python -m harness.seed                              # 205 nodes, 50 SKUs, ~1,200 sellable units
python -m harness.load --checkouts 5000             # the flash sale
python -m harness.check_invariants --expect-drained # stock conservation, safety stock, orders vs stock
python -m harness.replay --sample 500               # idempotent replay
python -m harness.seed && python -m harness.chaos   # kill -9 app1 mid-run, wait for it to drain
python -m harness.alloc_benchmark                   # split-shipment rate vs greedy
```

The mock payment provider declines 15% of charges and times out 5%, as in the
brief. `POST localhost:9000/control` can force an outcome for demos.

---

## Approach: what, how and why

### 1. Zero oversell without a global lock

**How.** Each stock change is one conditional update on a single `(node, sku)` row:

```sql
UPDATE stock SET reserved = reserved + :qty
WHERE node_id = :node AND sku = :sku
  AND on_hand - reserved - sold - safety_stock >= :qty
```

If it updates no row, someone else got the stock first. The cart's whole
transaction rolls back and is retried with fresh numbers, or answers `409`.

**Why.** Postgres locks only the rows being changed, so two replicas compete
only when they want the same item at the same node. A multi-line cart updates
its rows in a fixed `(node, sku)` order, so two carts can't deadlock. A `CHECK`
constraint on the table is a last line of defence if a bug ever slips through.

### 2. Holds that expire on their own

**How.** Every replica runs a background sweeper each second. It picks up
expired holds with `FOR UPDATE SKIP LOCKED` and returns their units.

**Why.** No API call is needed for stock to come back, and `SKIP LOCKED` lets
both replicas sweep side by side without releasing the same hold twice. Once
checkout starts, the reservation moves to `CHECKING_OUT`, so the sweeper can't
pull stock out from under a payment in progress.

### 3. Checkout as a saga that survives crashes

**How.** The order row stores the current step, and each step is saved
**before** the next side effect:

```
reservation HELD -> CHECKING_OUT, order PAYMENT_PENDING
charge card (order id = provider's idempotency key)
   approved -> PAID -> units sold, CONFIRMED
   declined -> units released, PAYMENT_DECLINED
   timeout  -> PAYMENT_UNKNOWN (units stay held)
```

The replica working on an order holds a 10-second **lease** on it. Every
update is conditional on the order's version and lease owner. If a replica
dies, its lease runs out, and a recovery worker on any replica picks the order
up from its saved step.

**Why.** Persisting every step means nothing lives only in a dead process's
memory. Version-checked updates stop a stalled replica that lost its lease
from overwriting newer progress. Re-sending a charge after a crash is safe
because the provider sees the same idempotency key and returns the first result.

### 4. Payment "unknown"

**How.** A timeout puts the order into `PAYMENT_UNKNOWN`. Stock stays held,
and the client gets `202` and polls the order. A reconciler asks the provider
what happened:

- **charged:** continue to allocation and confirm
- **declined:** release stock
- **no record after 10 s:** void the key at the provider, so a late charge is refused, then release and fail
- **still unknown after 90 s:** try to void it, release stock and fail; if the provider can't even confirm the void, the order is flagged for a refund

**Why.** Guessing either way is wrong: confirming risks shipping unpaid orders,
and failing risks charging customers for nothing. The 90-second cap keeps held
stock from outliving the brief's 6-minute window.

### 5. Idempotency on every write

**How.** The first request with a key claims it with a single
`INSERT ... ON CONFLICT`. A retry that arrives while the first is still running
waits and gets the same answer. The final response is stored as exact bytes,
so a replay is identical.

**Why.** A single statement means two replicas can't both claim the key. Once
a checkout has created an order, the key is linked to that order, so whichever
replica finishes the order also stores the response, even if the original
replica was killed.

### 6. Allocation: fewest shipments, then shortest distance

**How.** Only the set of nodes affects the cost, so the search works over node
sets. It tries every set of 1 node, then 2, and so on; the first size that can
cover the order is the minimum number of shipments. Within that size it keeps
the shortest total distance, and drops any branch that can no longer beat the
best found or can no longer cover the order. Nodes that a closer node can fully
replace are removed up front. Safety stock is never counted as available.

**Cost.** The worst case is exponential (C(n, k) sets), so each search is
capped at 50,000 steps or 20 ms. Past the cap it returns the best plan found so
far, or a greedy plan. In practice every search in the benchmark finished
exactly, in under 6 ms.

**Why.** The brief's own example shows greedy failing. Greedy picks the nearest
node for each line (W1 at 10 km plus S7 at 5 km: two shipments), when one
warehouse 40 km away (W2) has everything. Stock is held at the chosen nodes
when the cart is reserved, so allocation after payment can never come up short.

---

## Challenges along the way

- **The load test was slower than the app.** The first 5,000-checkout run
  managed only ~20 requests/s. Measuring instead of guessing showed the app and
  database almost idle, while the single-process load client sat at 98% CPU.
  Splitting the client across processes took the run from 243 s to 32 s, with
  no change to the engine.
- **Slow tests on Windows.** The test suite took 130 s because `localhost`
  tried IPv6 first while Docker listened only on IPv4. Using `127.0.0.1` cut it
  to under 20 s.
- **A subtle pruning bug, caught on paper.** "Drop a node if a nearer node has
  at least as much of each item" sounds safe, but fails when two half-stocked
  nodes are both needed for one line. The rule was tightened to "drop it only
  if a nearer node can ship its lines *in full*", and a test pins the case down.
- **Holds abandoned by a crash.** If a replica dies after reserving a cart but
  before checkout begins, that hold has no order to recover, so it returns when
  it expires (5 minutes). That is why the chaos run drains in about 300 s, not
  in a few seconds.

---

## Project layout

```
src/omni_inventory/     application code
  inventory/            stock holds, releases, the reserve flow
  allocation/           node selection, explanation, distance
  checkout.py           checkout saga, crash recovery, payment reconciliation
  idempotency.py        Idempotency-Key handling
  workers.py            sweeper, recovery and reconciler loops
  api.py                HTTP endpoints
db/migrations/          Postgres schema
deployment/nginx.conf   load balancer for the two replicas
harness/                data generator, mock payment provider, load, checks
tests/                  unit tests and integration tests against Postgres
```

---

## Known limits

- **Single Postgres instance.** It is the source of truth and a single point of failure; there is no replica or failover.
- **Unresolved payments need manual follow-up.** After 90 s the stock is released and the order is flagged `payment_unresolved_refund_required`, but nothing issues the refund automatically.
- **Holds abandoned by a crash take up to 5 minutes to return**, as explained above.
- **Nodes are fixed at reservation time.** If closer stock frees up before checkout, the order isn't re-planned.
- **Distance is straight-line**, not road distance or shipping cost.
- **Hot items queue on one row.** Every reservation of a popular item at one node waits on the same row lock. This is correct but limits throughput on very hot SKUs.
- **The mock payment provider keeps its state in memory**, so restarting it forgets past charges.
- **No authentication or rate limiting** on the API.

## With another week

1. **Sharded counters for hot SKUs.** Split a hot `(node, sku)` row into several shard rows and measure the throughput gain under the flash-sale load.
2. **Automatic refunds** for unresolved and voided payments, using an outbox table so they survive crashes.
3. **Re-plan allocation at confirm time**, moving holds to better nodes if any freed up.
4. **Metrics and tracing** (request rates, saga step durations, lock waits) to see where time goes under load.
5. **Postgres high availability** with a streaming replica and connection pooling.
6. **Automated cloud deployment** from the CI pipeline.
