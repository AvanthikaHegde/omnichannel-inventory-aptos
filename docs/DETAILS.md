# Omnichannel Inventory Engine: implementation details

[← Back to the README](../README.md)

A service that **reserves stock, takes payment and picks the warehouses or stores
that ship each order** for a fashion retailer selling online from 5 warehouses
and 200 stores. It is built to keep working correctly during a flash sale, when
thousands of shoppers want the same few items at the same moment.

### How to read this README

| You are... | Start with | Then |
|---|---|---|
| **Short on time** | [The problem](#1-the-problem) and [Results at a glance](#2-results-at-a-glance) | [Trade-offs, assumptions and scope](#7-trade-offs-assumptions-and-scope) |
| **New to the subject** | [Key terms in plain words](#3-key-terms-in-plain-words) | [The problem](#1-the-problem), then [What happens when things go wrong](#10-what-happens-when-things-go-wrong) |
| **Running or evaluating it** | [Getting started, step by step](#4-getting-started-step-by-step) | [Evaluating the solution](#5-evaluating-the-solution) |
| **Reviewing the engineering** | [Trade-offs, assumptions and scope](#7-trade-offs-assumptions-and-scope) | [How it works, and why](#8-how-it-works-and-why), [Allocation in depth](#9-allocation-in-depth-why-it-beats-greedy) |

## 1. The problem

During a 10-minute flash sale on 50 scarce products, the retailer's old system:

| What went wrong | Why it hurts |
|---|---|
| **Oversold** 1,800 units | Customers paid for items that didn't exist |
| **Split** orders into 3–4 shipments | Higher shipping cost, unhappy customers |
| Left stock **locked by abandoned carts** for hours | Items showed as unavailable while nobody was buying them |

This engine replaces it. It has to:

1. **Reserve** a cart's items for 5 minutes. If the shopper walks away, the items go back on sale by themselves.
2. **Check out** in four steps: confirm the reservation → charge payment → allocate fulfilment nodes → confirm the order. If any step fails, undo exactly what was done before it.
3. **Handle payment timeouts properly.** A timeout is neither a success nor a failure: the card may or may not have been charged.
4. **Choose fulfilment nodes** that ship the order in the **fewest shipments first**, then the **shortest total distance**. Each store keeps some **safety stock** that online orders must never use.
5. **Accept an `Idempotency-Key` on every write.** Sending the same request twice returns the original answer and never creates a second order, even if the first request is still running.
6. **Run as two copies (replicas)**, either of which can be killed with `kill -9` in the middle of a checkout.

The brief names four "hard core" problems, and each has its own section below:

- zero oversell across replicas **without one global lock**
- representing and resolving a payment **"unknown"**
- allocation as a **set-cover-style** problem where greedy gives wrong answers
- **saga recovery** after a crash

---

## 2. Results at a glance

Every check in the brief's Definition of Done passes. They were measured with
the harness in this repository on a laptop (Docker Desktop on Windows), using
the full stack of two replicas behind nginx.

| Check from the brief | Result |
|---|---|
| 5,000 concurrent checkouts across 50 SKUs (~1,200 units): `sold + reserved + available = initial` for every SKU and node | ✅ **Pass.** All 1,245 sellable units sold, **zero oversold** |
| No node falls below safety stock; no order allocated to a node without stock | ✅ **Pass.** All 216 units of safety stock untouched |
| 500 random idempotency keys replayed: identical responses, no new orders | ✅ **Pass.** 500 of 500 byte-for-byte identical; order count unchanged |
| One replica killed mid-run: after 6 minutes, reserved stock is 0 and the invariant still holds | ✅ **Pass.** Drained in **302 s**; the surviving replica finished the 80 orders the dead one was working on |
| Split-shipment rate strictly below the greedy baseline | ✅ **Pass.** **60.9%** vs **97.2%** for greedy, on 2,000 orders |

Completion levels from the brief:

| Level | Item | Status |
|---|---|---|
| 1 | Reserve with expiry and zero oversell on two replicas | ✅ |
| 1 | Checkout saga with undo on decline | ✅ |
| 1 | Idempotency keys on every write | ✅ |
| 2 | Correct handling of payment "unknown" | ✅ |
| 2 | Allocation beats greedy on the split-shipment test set | ✅ |
| 2 | Recovers after `kill -9` with no leaked reservations | ✅ |
| 3 | Allocation explanation API ("why this node") | ✅ `GET /orders/{id}/allocation/explain` |
| 3 | Hot-SKU handling (sharded counters) | ❌ Left out on purpose; see [Known limits](#74-known-limits) |

More numbers from the same runs:

| | |
|---|---|
| Flash-sale outcome (5,000 checkouts) | 483 confirmed straight away · 87 payment declined · 34 payment unknown (18 later confirmed, 16 safely failed) · 4,396 out of stock · **0 errors** |
| Throughput with 200 concurrent clients | 126–156 checkouts per second across runs · p50 ~1.1 s |
| Allocator speed | p50 0.19 ms · p99 1.3 ms · slowest 5.3 ms per order |
| Shipments per order | **1.62** (ours) vs 3.26 (greedy) |
| Automated tests | **373**, run on every push by GitHub Actions |

---

## 3. Key terms in plain words

| Term | Meaning |
|---|---|
| **SKU** | One specific product, e.g. "blue shirt, size M". The sample data has 50. |
| **Node** | A place that holds stock and can ship it: a **warehouse** (W1–W5) or a **store** (S001–S200). |
| **On hand** | Units physically sitting at a node. |
| **Reservation / hold** | Units set aside for one shopper's cart for 5 minutes, so nobody else can buy them meanwhile. |
| **Sold** | Units in confirmed orders. |
| **Safety stock** | Units a store keeps back for walk-in customers. Online orders must never use them. |
| **Sellable online** | On hand − reserved − sold − safety stock. |
| **Oversell** | Selling more units than exist. The main thing this system must never do. |
| **Allocation** | Deciding which node(s) ship each part of an order. |
| **Split shipment** | One order sent as several parcels from several nodes. Costs more; we want as few as possible. |
| **Greedy** | A simple strategy that takes the nearest node for each item separately. Used here only as the baseline to beat. |
| **Replica** | One running copy of the application. There are two, so one can fail without taking the shop down. |
| **Load balancer (nginx)** | The front door that spreads requests across the two replicas. |
| **Idempotency key** | A unique label the client puts on a request. Sending the same label again returns the first answer instead of doing the work twice, so a retry can never create a second order or a second charge. |
| **Saga** | A multi-step process (reserve → pay → allocate → confirm) where each step is saved, and each failure has a matching undo step. |
| **Lease** | A short-lived "I'm working on this order" marker. If the replica holding it dies, the lease runs out and the other replica takes over. |
| **Payment "unknown"** | The payment provider didn't answer in time, so we don't yet know whether the card was charged. |
| **Reconciler / sweeper** | Background jobs: the reconciler finds out what happened to "unknown" payments; the sweeper returns expired holds to stock. |
| **Invariant** | A rule that must always be true, e.g. `sold + reserved + available = what we started with`. |
| **`kill -9`** | Stopping a program instantly, with no chance to clean up. The harshest kind of crash. |
| **p50 / p95** | Response times: half the requests were faster than p50; 95% were faster than p95. |

---

## 4. Getting started, step by step

Allow about **15 minutes** the first time, most of it Docker downloading images.

Commands are shown for **bash** (macOS, Linux, or Git Bash on Windows). Where
**Windows PowerShell** needs something different, it is shown separately.

### Step 0. Install the prerequisites

| Tool | Why it's needed | Check it's installed | Where to get it |
|---|---|---|---|
| **Docker Desktop** (Docker Engine + Compose v2) | Runs the whole system | `docker compose version` | docker.com/products/docker-desktop |
| **Git** | Downloads the code (optional if you have the zip) | `git --version` | git-scm.com |
| **Python 3.11 or newer** | Only for the tests and evaluation scripts, **not** to run the system | `python --version` (Windows: `py -3.11 --version`) | python.org |

Also make sure that:

- **Docker Desktop is running.** Its whale icon should say "running".
- **Ports 8080, 5432 and 9000 are free.** If one isn't, see [Troubleshooting](#18-troubleshooting).
- You have about **2 GB of free memory** for the containers.

### Step 1. Get the code

```bash
git clone https://github.com/AvanthikaHegde/omnichannel-inventory-aptos.git
cd omnichannel-inventory-aptos
```

Or unzip the submitted archive and open a terminal **inside the unzipped folder**,
the one that contains `docker-compose.yml`. Every command below runs from there.

### Step 2. Start the system

```bash
docker compose up -d --build --wait
```

This builds the app, starts five containers, and waits until all of them report healthy.
The first run takes a few minutes; later runs take seconds.

| Container | What it is | Reachable at |
|---|---|---|
| `nginx` | Load balancer in front of both replicas: **the address you use** | http://localhost:8080 |
| `app1`, `app2` | Two identical copies of the engine | through nginx only |
| `postgres` | PostgreSQL 16 database, the single source of truth | `127.0.0.1:5432` (this machine only) |
| `payment` | Mock payment provider (15% declines, 5% timeouts) | `127.0.0.1:9000` (this machine only) |

The database schema is created automatically the first time Postgres starts.

### Step 3. Check that it's working

```bash
curl localhost:8080/healthz
```

PowerShell:

```powershell
Invoke-RestMethod http://localhost:8080/healthz
```

Expected: `{"status":"ok","replica":"app1"}`. Run it a few times and the replica
changes between `app1` and `app2`, which shows nginx is using both copies.

You can also run `docker compose ps`: all five containers should be `Up`, and the
ones with health checks should say `(healthy)`.

### Step 4. Set up Python (for tests and evaluation scripts)

bash:

```bash
python -m venv .venv
source .venv/bin/activate              # Git Bash on Windows: source .venv/Scripts/activate
pip install -r requirements-dev.txt
pip install -e .
```

PowerShell:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pip install -e .
```

If PowerShell refuses to run `Activate.ps1`, run
`Set-ExecutionPolicy -Scope Process Bypass` once in that window, then try again.

Your prompt now starts with `(.venv)`. Activate the environment again in any new terminal.

### Step 5. Load the sample data

```bash
python -m harness.seed
```

Expected: `seeded 205 nodes, 50 SKUs, 387 stock rows, 1245 units sellable online`.

This creates the flash-sale scenario: 5 warehouses, 200 stores and 50 products,
with about 1,200 units sellable online. Running it again **resets** the stock to
this starting point and clears all orders, so you can repeat any experiment.

### Step 6. Place your first order

bash:

```bash
curl -X POST localhost:8080/checkout \
  -H "Idempotency-Key: my-first-order" -H "Content-Type: application/json" \
  -d '{"lines":[{"sku":"SKU01","qty":1}],"ship_to":{"lat":12.97,"lon":77.59}}'
```

PowerShell:

```powershell
$body = @{ lines = @(@{ sku = "SKU01"; qty = 1 }); ship_to = @{ lat = 12.97; lon = 77.59 } } | ConvertTo-Json -Depth 5
Invoke-RestMethod -Method Post -Uri http://localhost:8080/checkout `
  -Headers @{ "Idempotency-Key" = "my-first-order" } -ContentType "application/json" -Body $body
```

Expected, most of the time:

```json
{"status":"CONFIRMED","order_id":"...","reservation_id":"...","amount_minor":4699,
 "shipments":[{"node_id":"S165","lines":[{"sku":"SKU01","qty":1}]}]}
```

The mock payment provider is random on purpose, so about 1 in 7 orders comes back
`PAYMENT_DECLINED` and about 1 in 20 comes back `PAYMENT_UNKNOWN`. That is
expected; [Evaluating the solution](#5-evaluating-the-solution) shows how to
force each outcome.

**Send the exact same command again.** You get the same `order_id` back, and no
second order is created. That is the idempotency key at work.

### Step 7. Run the automated tests

Keep the system running, because the integration tests use its Postgres container:

```bash
pytest tests -q
```

Expected: `373 passed` in under a minute. The tests create their own separate
database (`inventory_test`), so they never touch your sample data.

### Step 8. Stop the system

```bash
docker compose down        # stop, keep the data
docker compose down -v     # stop and delete the database too
```

---

## 5. Evaluating the solution

### The brief's Definition of Done, one command each

Run these in order, with the system up and the Python environment active. Every
check script **prints PASS or FAIL and exits with a non-zero status on failure**,
so it can also be used in automation.

| # | What it checks | Command | Takes | PASS looks like |
|---|---|---|---|---|
| 1 | Fresh starting stock | `python -m harness.seed` | 2 s | `seeded 205 nodes, 50 SKUs, ...` |
| 2 | 5,000 concurrent checkouts | `python -m harness.load --checkouts 5000` | ~40 s | A summary with **no `null` or 5xx status codes** |
| 3 | No oversell; safety stock untouched; orders agree with stock | wait ~20 s, then `python -m harness.check_invariants --expect-drained` | 2 s | `PASS: all invariants hold and the system is drained` |
| 4 | 500 replayed idempotency keys | `python -m harness.replay --sample 500` | 10 s | `PASS: every replay matched its original and no new orders were created` |
| 5 | `kill -9` a replica mid-run | `python -m harness.seed && python -m harness.chaos` | ~6 min | `PASS: drained with every invariant holding, ...s after the kill` |
| 6 | Allocation vs greedy | `python -m harness.alloc_benchmark` | 5 s | `PASS: split-shipment rate 60.9% vs greedy baseline 97.2%` |

Notes:

- **Why wait before step 3?** A few payments time out during the load. The reconciler needs up to ~15 s to settle them. Without `--expect-drained` the check can run straight away; it then checks stock conservation but allows open holds.
- **Step 5 takes about 5 minutes on purpose.** Carts that the killed replica had reserved, but not yet started checking out, can only come back through normal 5-minute expiry. See [Known limits](#74-known-limits).
- **Step 5 needs Docker on the same machine**, because it runs `docker compose kill` and `docker compose start`.
- Every request and response from step 2 is saved to `harness/out/requests.jsonl`. Step 4 replays from that file.

### Try the tricky cases by hand

All of these use the commands from [Step 6](#step-6-place-your-first-order).
Use a **new** `Idempotency-Key` for each new order.

**Force a payment outcome.** The mock provider accepts `approve`, `decline`,
`timeout_charged` (times out, but the card *was* charged) and `timeout_lost`
(times out, and the charge never arrived):

```bash
curl -X POST localhost:9000/control -H "Content-Type: application/json" -d '{"force":"decline"}'
```

| Forced outcome | First answer | `GET /orders/{id}` about 15 s later |
|---|---|---|
| `decline` | `402` `PAYMENT_DECLINED`, stock already back | unchanged |
| `timeout_charged` | `202` `PAYMENT_UNKNOWN`, stock still held | `CONFIRMED` |
| `timeout_lost` | `202` `PAYMENT_UNKNOWN`, stock still held | `FAILED`, reason `payment_not_charged`, stock back |

Put it back to random afterwards with `-d '{"force":""}'`.

**Replay a request.** Send the same checkout twice with the same key: same
answer, same `order_id`, one order. Change the body but keep the key: `422 IDEMPOTENCY_KEY_REUSED`.

**Ask why a node was chosen:**

```bash
curl localhost:8080/orders/<order_id>/allocation/explain
```

**Kill a replica yourself** while sending orders:

```bash
docker compose kill -s SIGKILL app1     # the shop keeps working through app2
curl localhost:8080/healthz             # always answers "app2" now
docker compose start app1               # app1 rejoins within a few seconds
```

**Watch the stock of one product:**

```bash
curl localhost:8080/stock/SKU01
```

---

## 6. Using the API

All write requests need an `Idempotency-Key` header. Use a new unique value for
each new action, and the **same** value when retrying that action.

### Endpoints

| Method | Path | What it does |
|---|---|---|
| `POST` | `/reservations` | Holds a cart's items for 5 minutes |
| `POST` | `/checkout` | Checks out a reservation, or reserves and checks out in one call |
| `GET` | `/orders/{id}` | Current state of an order |
| `GET` | `/orders/{id}/allocation/explain` | Why each node was chosen or rejected |
| `GET` | `/reservations/{id}` | A reservation and the units it holds |
| `GET` | `/stock/{sku}` | Stock levels for one SKU at every node |
| `GET` | `/healthz` | Health check; also tells you which replica answered |

### Reserve, then check out

```bash
curl -X POST localhost:8080/reservations \
  -H "Idempotency-Key: res-1" -H "Content-Type: application/json" \
  -d '{"cart_id":"cart-42","lines":[{"sku":"SKU01","qty":2}],"ship_to":{"lat":12.97,"lon":77.59}}'
```

```json
{"reservation_id":"7330...","status":"HELD","expires_at":"2026-12-09T10:05:00+00:00",
 "lines":[{"node_id":"S165","sku":"SKU01","qty":2}],"shipment_count":1}
```

```bash
curl -X POST localhost:8080/checkout \
  -H "Idempotency-Key: chk-1" -H "Content-Type: application/json" \
  -d '{"reservation_id":"7330..."}'
```

You can also skip the reservation step and send `lines` + `ship_to` straight to `/checkout`.

### What the status codes mean

| Code | Meaning | What the client should do |
|---|---|---|
| `201` | Reservation held, or order **CONFIRMED** | Done |
| `202` | Order is **PAYMENT_UNKNOWN**: the payment provider didn't answer in time | Poll `GET /orders/{id}` until it settles (usually within seconds) |
| `402` | **PAYMENT_DECLINED**, or the order **FAILED** because payment couldn't be confirmed | Show the customer; stock has already been put back |
| `409` | `OUT_OF_STOCK`, or `RESERVATION_NOT_HELD` (expired / already used), or `REQUEST_IN_PROGRESS` | Don't retry for stock errors; for `REQUEST_IN_PROGRESS`, retry with the same key |
| `422` | `IDEMPOTENCY_KEY_REUSED`: same key, different request body | Use a new key for a new request |
| `400` | `IDEMPOTENCY_KEY_REQUIRED` | Add the header |

### Order states

| State | Meaning | Final? |
|---|---|---|
| `PAYMENT_PENDING` | Stock is held, payment is being charged | No |
| `PAYMENT_UNKNOWN` | Payment timed out; the reconciler is finding out what happened | No |
| `PAID` | Payment succeeded; about to confirm | No |
| `CONFIRMED` | Units are sold and the order will ship | ✅ |
| `PAYMENT_DECLINED` | Card declined; stock put back | ✅ |
| `FAILED` | Payment never went through (or couldn't be confirmed); stock put back | ✅ |

### Reservation states

| State | Meaning |
|---|---|
| `HELD` | Units are held for this cart until `expires_at` |
| `CHECKING_OUT` | Checkout has started; the expiry sweeper leaves it alone |
| `CONSUMED` | Order confirmed; the held units became sold units |
| `RELEASED` | Expired, declined or failed; units went back on sale |

---

## 7. Trade-offs, assumptions and scope

### 7.1 Key design decisions

| Decision | Alternatives considered | Why this one | What it costs |
|---|---|---|---|
| **PostgreSQL is the single source of truth**; replicas keep no state | Counters in Redis; state in each replica's memory | One transactional store makes multi-row changes atomic and survives crashes; any replica can serve any request | A single point of failure; total throughput is bounded by one database |
| **Conditional single-row updates** for every stock change | A global lock; `SELECT ... FOR UPDATE` then update; `SERIALIZABLE` transactions | Contention only on the exact `(node, SKU)` row being bought; the database itself refuses an oversell | Very hot rows queue up; a cart must retry when stock moves under it |
| **Nodes are chosen when the cart is reserved**, and units held there | Hold stock "somewhere", choose nodes after payment | The allocation step after payment can never come up short | A better plan that appears before checkout isn't used |
| **Exact search with a hard budget** for allocation | Greedy; an integer-programming solver | Optimal per order, no extra dependencies, under 6 ms in practice | Exponential in the worst case (hence the 20 ms cap); plans one order at a time, not globally |
| **Saga state stored on the order row**, recovered by polling with leases | A separate saga table; a message queue; `LISTEN/NOTIFY`; lease heartbeats | Fewer moving parts; recovery is just a query; every step is a normal transaction | Take-over after a crash waits for the 10 s lease; idle polling adds a little database load |
| **Payment "unknown": hold stock, ask the provider, void, give up at 90 s** | Treat a timeout as a decline, or as a success; hold until resolved | Never ships an unpaid order and never silently keeps a customer's money | Stock is held up to 90 s; a rare unresolvable case needs a manual refund |
| **Idempotency records in PostgreSQL**, storing the exact response bytes | A cache such as Redis; rebuilding the response on replay | Same transactional store as the orders; replays are byte-identical | Records grow forever until a cleanup job is added |
| **5-minute holds released by a background sweeper** | Time-to-live keys in Redis; releasing on the next read | No extra infrastructure; both replicas sweep safely side by side | A hold orphaned by a crash takes up to 5 minutes to return |
| **nginx in front of two replicas**, clients retry with the same key | Sticky sessions; an orchestrator such as Kubernetes | Simple and transparent; matches the brief | nginx only fails over requests that never reached a replica; others rely on the client's retry |

### 7.2 Assumptions

- **Stock on hand doesn't change during the sale.** In-store sales, deliveries and returns aren't modelled.
- **Safety stock is set per node and SKU.** In the sample data, only stores have it.
- **The shipping address is given as latitude/longitude**, and distance is the straight-line distance to each node.
- **The payment provider supports idempotency keys, lookup by key, and void.** The mock does; real providers commonly do.
- **Clients retry with the same `Idempotency-Key`** when they get no answer, and treat `202` as "check back later".
- **One line of an order may ship from more than one node** if no single node has the full quantity.
- **A checkout that started inside the 5-minute hold is allowed to finish**, even if it runs past the hold's expiry.
- **One currency.** Prices are stored in minor units (paise / cents) on each SKU.
- **The sample data is synthetic** and generated from a fixed seed, so every run starts from the same 1,245 sellable units.
- **One region, one database.**

### 7.3 Scope

| In scope (built and tested) | Deliberately left out | Why it was left out |
|---|---|---|
| Reserve with expiry, zero oversell on two replicas | **Hot-SKU sharded counters** (Level 3) | Time-boxed; correctness of the hard core came first. Plan in [With another week](#17-with-another-week) |
| Checkout saga with undo, crash recovery | **Automatic refunds** | The order is flagged instead; refunds need an outbox and real provider semantics |
| Payment "unknown" handling | **Authentication and rate limiting** | Not part of the brief; would sit in front of the API |
| Idempotency on every write | **A real payment provider** | The brief asks for a mock with set failure rates |
| Allocation that beats greedy, with explanations | **A user interface** | The brief is an API and its evaluation |
| Harness: data, load, checks, replay, chaos, benchmark | **Automated cloud deployment** | Runs with one command locally or on a cloud server (manual EC2 steps are in the README); a CI-driven deploy is future work |

### 7.4 Known limits

- **One PostgreSQL instance.** It is the single source of truth and a single point of failure. There is no standby or automatic failover.
- **Unresolved payments need manual follow-up.** If the provider can't confirm a void after 90 s, stock is released and the order is flagged `payment_unresolved_refund_required`, but nothing issues the refund automatically.
- **Holds orphaned by a crash take up to 5 minutes to return**, because there is no order yet to recover, only the hold.
- **Nodes are fixed at reservation time.** If closer stock frees up before checkout, the order isn't re-planned.
- **Orders are planned one at a time.** Planning many orders together could reduce splits across all of them.
- **Distance is a straight line** between coordinates, not road distance or real shipping cost.
- **Very popular items queue on a single row.** Every reservation of one item at one node waits on the same row lock. It stays correct, but caps throughput for extremely hot SKUs. (Hot-SKU sharding was a Level 3 item, left out on purpose.)
- **The mock payment provider keeps its state in memory**, so restarting it forgets past charges.
- **No authentication or rate limiting** on the API.
- **Idempotency records are never cleaned up**; a production system would expire them after a few days.

---

## 8. How it works, and why

### 8.1 The building blocks

- **Two app replicas** run the same code and keep **no state of their own**. Everything that matters (stock, holds, orders, saga progress, idempotency records) lives in **PostgreSQL**. If a replica dies, nothing is lost.
- **nginx** spreads requests across the replicas. If one is down, it sends traffic to the other.
- Each replica also runs **three background jobs**:

| Job | Runs | What it does |
|---|---|---|
| Expiry sweeper | every second | Releases holds whose 5 minutes are up |
| Saga recovery | every second | Picks up checkouts whose replica died or stalled |
| Payment reconciler | every second | Finds out what happened to payments that timed out |

Both replicas run all three jobs at once. They never step on each other,
because each job claims its rows with `FOR UPDATE SKIP LOCKED`: rows another
replica is already handling are simply skipped.

### 8.2 Stock counters

Every `(node, SKU)` pair is one row in the `stock` table:

| Column | Meaning |
|---|---|
| `on_hand` | Units physically at the node (never changes during a sale) |
| `reserved` | Units held for carts that haven't finished checkout |
| `sold` | Units in confirmed orders |
| `safety_stock` | Units the store keeps back; online orders may not use them |

From these: **available** = `on_hand − reserved − sold`, and **sellable online** = `available − safety_stock`.

### 8.3 Zero oversell without a global lock

**What:** two shoppers on two replicas must never both get the last unit.

**How:** every reservation is a single conditional update on one row:

```sql
UPDATE stock SET reserved = reserved + :qty
WHERE node_id = :node AND sku = :sku
  AND on_hand - reserved - sold - safety_stock >= :qty
```

If the row doesn't have enough sellable stock, the update changes **zero
rows**. The code sees that, rolls back the whole cart, and tries again with
fresh numbers (up to 5 times) before answering `409 OUT_OF_STOCK`.

**Why this works:**

- **Postgres locks only that one row** while updating it. Two shoppers fighting over the last unit queue on that row; the second one then sees there's nothing left. Shoppers buying different items, or the same item at different nodes, never wait for each other. That is the "no global lock" requirement.
- **Multi-line carts can't deadlock.** Rows are always updated in the same `(node, sku)` order, so two carts can never each hold a row the other one needs.
- **A database safety net.** A `CHECK` constraint on the table (`reserved + sold ≤ on_hand − safety_stock`) makes overselling impossible even if a bug ever got past the code.

### 8.4 Holds that expire by themselves

**How:** the sweeper on each replica runs every second, finds `HELD`
reservations past `expires_at`, and puts their units back, all in one transaction.

**Why:**

- No API call is needed, which the brief requires.
- With `SKIP LOCKED`, both replicas can sweep at once without releasing the same hold twice.
- When checkout begins, the reservation moves to `CHECKING_OUT`, so the sweeper can't take stock away from a payment in progress. From then on, the checkout saga owns it.

### 8.5 Checkout as a saga that survives crashes

A checkout touches an outside system (the payment provider), so it can't be one
database transaction. Instead it is a **saga**: a sequence of steps where each
step is **saved before the next side effect**, and each failure has a defined undo.

| Step | Saved in one transaction | If this goes wrong |
|---|---|---|
| 1. Begin | Reservation `HELD → CHECKING_OUT`; new order `PAYMENT_PENDING` | Reservation expired or already used → `409`, nothing to undo |
| 2. Charge | Order → `PAID`, or `PAYMENT_DECLINED`, or `PAYMENT_UNKNOWN` | Declined → release the held units in the same transaction |
| 3. Allocate + confirm | Reservation → `CONSUMED`; units `reserved → sold`; order → `CONFIRMED` | Can't run short: the units were already held at these exact nodes |

**Who carries on if a replica dies?**

- The replica working on an order holds a **10-second lease** on it (`lease_owner`, `lease_until` in the order row).
- The **recovery job** on every replica looks for active orders whose lease has expired, takes the lease, and continues from the saved step.
- Every update checks the order's **version and lease owner** (`WHERE version = :v AND lease_owner = :me`). If a slow replica wakes up after losing its lease, its updates simply match nothing, so it **can't overwrite newer progress**.

**Is it safe to retry a payment?** Yes. The **order id is sent as the
provider's idempotency key**, so if a crash happens right after charging and
another replica charges again, the provider returns the first result and the
card is charged only once. The tests check this exact case.

### 8.6 Payment "unknown"

A timeout means the provider might have charged the card, or might never have
received the request. Guessing either way is wrong: confirming risks shipping
unpaid orders, and failing risks charging customers for nothing.

**How it's handled:**

1. The order goes to `PAYMENT_UNKNOWN`. **The stock stays held.** The client gets `202` with the order id.
2. The reconciler asks the provider `GET /charges/{order id}`, first after 1 second and then with growing gaps (2 s, 4 s, 8 s, up to 10 s):

| Provider says | Engine does |
|---|---|
| Charged | Continue: confirm the order |
| Declined | Release stock → `PAYMENT_DECLINED` |
| No record, and 10 s have passed | **Void** the key at the provider (so a late charge is refused), release stock → `FAILED` |
| Still can't tell after 90 s | Try to void, release stock → `FAILED`. If even the void can't be confirmed, the order is flagged `payment_unresolved_refund_required` |

**Why the 10-second wait:** "no record" straight after a timeout could mean
the charge is still on its way. Waiting a little, then voiding, closes that
gap: once voided, the provider refuses the charge if it arrives late.

**Why the 90-second limit:** held stock must not outlive the brief's 6-minute
window, even if the provider is down.

### 8.7 Idempotency on every write

**How:**

1. The first request with a key **claims** it with a single `INSERT ... ON CONFLICT` statement. Only one request can win, even across replicas.
2. The winner does the work and stores the **exact response bytes** against the key.
3. A retry that arrives **while the first is still running** waits (checking every 50 ms) and then returns the stored response.
4. A retry that arrives later gets the stored response straight away.
5. Reusing a key with a **different** body is rejected with `422`.

**What if the replica that owns the key dies?**

- If it had already created an order, the key is **linked to that order**. Whichever replica finishes the order also stores the response, so waiting retries still get an answer.
- If it died before creating an order, its claim expires after 30 seconds, and a retry takes over and runs the request from scratch.

**A detail worth knowing:** a replay returns the **original** response. If the
first answer was `202 PAYMENT_UNKNOWN`, a replay still says `202`, even if the
order has since been confirmed. That is what "a replay returns the original
result" means; the current state is always available from `GET /orders/{id}`.

---

## 9. Allocation in depth: why it beats greedy

### The problem

An order has several lines, and the same item may be in stock at many nodes. We
want the **fewest shipments**, and among plans with that many shipments, the
**shortest total distance**. Picking the smallest set of nodes that covers
everything is a **set-cover** problem, which is NP-hard in general.

### Greedy is the baseline, not what we use

The obvious approach is **greedy**: for each line, take the nearest node that
has it. The brief's own example shows why that's wrong:

> Order: 1×A, 1×B, 1×C.
> W1 (10 km) has A and B. S7 (5 km) has C. W2 (40 km) has A, B and C.
>
> **Greedy** picks W1 for A and B, then S7 for C: **2 shipments**.
> **Correct answer:** ship everything from W2: **1 shipment**.

**This engine does not use greedy to choose nodes.** Greedy appears in only two places:

1. **As the baseline** in the benchmark, because the brief asks for its split rate to be printed and beaten.
2. **As an emergency fallback** if the real search ever hits its time limit. In the 2,000-order benchmark, this happened **zero times**.

### What we use instead: an exact, bounded search

The search finds the **optimal** plan for the brief's objective:

1. **Clean up the candidates.** Ignore nodes with nothing sellable for this order. Cap each node's units at the quantity ordered.
2. **Remove nodes that can never help.** If a node that is **no farther away** can ship **in full** every line this node could help with, swapping one for the other never costs an extra shipment or extra distance, so this node can be dropped.
3. **Search by number of shipments.** Try every set of 1 node. If none covers the order, try every set of 2 nodes, and so on. The **first size that works is the minimum** number of shipments.
4. **Within that size, find the shortest distance (branch-and-bound).** Nodes are tried nearest first, and a branch is abandoned as soon as either:
   - even the nearest remaining nodes would make it longer than the best plan found so far, or
   - the remaining nodes together can't cover the order.
5. **Split lines when needed.** If no single node has the full quantity of a line, the units are drawn from the chosen nodes, nearest first.

### Its cost, and how it's kept in check

The worst case is exponential (checking C(n, k) node sets), so every search has
a hard budget of **50,000 steps or 20 ms**. If the budget runs out, it returns
the best plan found so far (still with the minimum number of shipments, if one
was found), or the fallback plan, marked `"exact": false`.

In practice the cleanup steps leave only a handful of candidates. On the
benchmark, **every single order was solved exactly**, in 0.19 ms typically and
5.3 ms at worst.

### Is there anything better?

| Alternative | Would it help? |
|---|---|
| A mathematical solver (integer programming, e.g. OR-Tools) | **Same answer.** Our search already finds the optimum per order. A solver only pays off for far larger problems, and adds a heavy dependency. |
| Planning many orders together | **Could reduce splits overall.** One order can use up stock that a later order needed. But it means waiting to collect a batch, which conflicts with instant holds during a flash sale. |
| Re-planning at checkout | **Slightly better plans** if closer stock freed up after the cart was reserved. Listed under [With another week](#17-with-another-week). |

### Why allocation happens at reservation time

The engine plans the nodes **when the cart is reserved**, and holds the units
**at those exact nodes**. So when the saga reaches its "allocate" step after
payment, the stock is guaranteed to be there; the step only turns held units
into sold units. The alternative (holding stock "somewhere" and choosing nodes
after payment) can find, after the customer has paid, that the planned node has
run out.

### Asking "why this node?"

`GET /orders/{id}/allocation/explain` returns the decision for every node that
had stock for the order:

```json
{
  "objective": "fewest shipments, then shortest total distance",
  "shipment_count": 1, "total_distance_km": 40.0, "exact": true,
  "shipments": [{"node_id": "W2", "distance_km": 40.0, "lines": [...]}],
  "nodes": [
    {"node_id": "S7", "decision": "rejected", "reason": "not_in_best_plan", ...},
    {"node_id": "W1", "decision": "rejected", "reason": "not_in_best_plan", ...},
    {"node_id": "W2", "decision": "chosen",   "reason": "part of the best plan", ...}
  ],
  "greedy_baseline": {"shipment_count": 2, "total_distance_km": 15.0, "nodes": ["S7", "W1"]}
}
```

Possible reasons for rejection: `not_in_best_plan`, `safety_stock` (its free
units are all safety stock), and `dominated_by:<node>` (a node no farther away
covers everything it could).

---

## 10. What happens when things go wrong

| Failure | What the system does | Result |
|---|---|---|
| Two shoppers want the last unit at the same instant | Both updates queue on one row; the second finds nothing left | One `201`, one `409`. Never two sales |
| Shopper abandons the cart | Sweeper releases the hold after 5 minutes | Stock back on sale, no API call needed |
| Card declined | Release the held units and close the order, in one transaction | `402 PAYMENT_DECLINED`, stock back to where it was |
| Payment provider times out | Keep stock held; reconciler finds out what happened | `202`, then confirmed or failed automatically |
| Payment provider is down for a long time | After 90 s: release stock, fail the order, flag for refund if needed | Stock never stays locked |
| Replica killed mid-checkout | Its lease expires (10 s); the other replica finishes the order | Order completes; card charged once |
| Replica killed between "reserve" and "start checkout" | That hold has no order yet, so it expires normally | Stock returns within 5 minutes |
| Replica killed while a request is in flight | Client gets `502` from nginx and retries with the same key | Gets the original answer, no duplicate order |
| Slow replica wakes up after losing its lease | Its updates are fenced off by the version check | Can't overwrite newer progress |
| Same request sent twice | Idempotency key returns the stored response | Identical answer, one order |
| A bug tries to oversell | Database `CHECK` constraint rejects the write | Transaction fails instead of overselling |

---

## 11. The brief's examples, one by one

Every worked example in the brief has an automated test against real
PostgreSQL with two replicas:

| Brief scenario | Expected | Test |
|---|---|---|
| Hold and expiry: 10 at W1, reserve 3 | 7 available / 3 reserved, then 10 / 0 after expiry, no API call | `test_hold_then_expiry_returns_stock_without_an_api_call` |
| Last-unit race on two replicas | Exactly one `201`, one `409`; sold = 1 | `test_last_unit_race_across_two_replicas` |
| Payment declined | Reservation released, no allocation, `PAYMENT_DECLINED`, stock back | `test_decline_releases_exactly_what_was_held` |
| Payment unknown | Stock not released; reconcile; charged → continue, not charged → release and fail | `test_unknown_payment_keeps_stock_held_until_reconciled`, `test_unknown_payment_that_never_charged_is_voided_and_released` |
| Fewest shipments (W1 / S7 / W2) | Everything from W2; greedy is wrong | `test_fewest_shipments_beats_nearest_node` (API) and `test_one_far_shipment_beats_two_near_ones` (unit) |
| Safety stock: S7 has 3 of A, safety 2 | Only 1 sellable online; an order for 2 goes elsewhere | `test_safety_stock_pushes_the_order_to_another_node` |
| Idempotent replay: `k-77` retried before the first call finishes | Same order id and status; only one order | `test_retry_while_first_call_runs_gets_the_same_order` |
| Crash mid-saga: R1 killed after payment, before allocation | R2 finds the saga and finishes it; nothing stays reserved | `test_crash_after_payment_is_finished_by_the_other_replica` |

---

## 12. Testing

**373 tests** in two groups. GitHub Actions runs all of them on every push,
along with linting and a check that the full Docker stack starts with both
replicas answering through nginx.

### Unit tests (no database)

| File | What it proves |
|---|---|
| `test_allocator.py` | The brief's examples; ties go to the shorter distance; lines split correctly; the pruning rule never removes a node that's needed; **matches a brute-force optimum on 150 random cases**; **never uses more shipments than either greedy on 150 more**; same input gives the same plan every time; a valid plan even when the budget runs out |
| `test_seed.py` | The generated data has the brief's shape (5 warehouses, 200 stores, 50 SKUs, ~1,200 sellable units) and is the same for the same seed |
| `test_load.py` | Only missing answers are retried; a client survives a dropped connection and a `502`, **keeping the same key** |
| `test_replay.py` | Replays resend the original key and body; any changed status or body is reported |
| `test_chaos.py` | The "wait until drained" loop, using a fake clock so no test sleeps |
| `test_alloc_benchmark.py` | The benchmark compares like with like, and our allocator wins |

### Integration tests (real PostgreSQL, two replicas)

| File | What it proves |
|---|---|
| `test_reservations.py` | Holds, expiry without an API call, two sweepers never double-release, node choice, safety stock, explanation API |
| `test_concurrency.py` | Last-unit race across replicas; **300 shoppers at once** never oversell any node |
| `test_checkout_saga.py` | Decline undo; payment unknown (charged / never charged / still unsure); **crash after payment** finished by the other replica; **crash between charging and saving** never charges twice; a stale replica can't overwrite progress |
| `test_idempotency.py` | Retry while the first call runs; replays are byte-identical; out-of-stock answers are replayed too; key reuse rejected; missing key rejected; crashed owner's request answered by saga recovery |
| `test_invariant_checker.py` | The checker passes honest data, and **catches each kind of corruption we plant** (fake sold count, drifting reserved count, stock from nowhere, eating into safety stock, confirmed order with its stock returned, stuck orders, missing seed rows) |

A crash is simulated with an exception that bypasses all normal error handling,
just like `kill -9`, at named points in the saga. The real `kill -9` is
exercised by the chaos run in the harness.

---

## 13. The harness: reproducing every result

The harness is kept in `harness/`, separate from the application code, as the
brief asks. Every check script exits with a **non-zero status** if it fails,
so it can be used in automation.

| Script | What it does |
|---|---|
| `harness/seed.py` | Creates the flash-sale data: 5 warehouses on the city edge, 200 stores across it, 50 SKUs, each stocked in 2 warehouses and 4–7 stores, with store safety stock. ~1,200 units sellable online. Saves the starting stock for the checker. |
| `harness/mock_payment/` | The mock payment provider: 15% declines, 5% timeouts (half of which secretly charged), lookups, voids, and a `/control` endpoint to force outcomes |
| `harness/load.py` | Fires concurrent checkouts with random 1–3 line carts. Retries with the same key when there's no real answer. Saves every request and response. |
| `harness/check_invariants.py` | Checks stock conservation, that counters match the reservations behind them, safety stock, and that orders agree with stock. `--expect-drained` also requires nothing reserved and nothing stuck. |
| `harness/replay.py` | Resends 500 earlier requests with their original keys; every answer must match exactly, and no order may be created |
| `harness/chaos.py` | Runs the load, `kill -9`s a replica a few seconds in, restarts it, then waits up to 6 minutes for everything to drain |
| `harness/alloc_benchmark.py` | Plans 2,000 orders with both greedy and our allocator on identical input, and compares |

### Running them

The step-by-step commands, timings and what PASS looks like are in
[Evaluating the solution](#5-evaluating-the-solution).

### Sample output

**Load**, 5,000 checkouts, 200 at a time:

```json
{"checkouts": 5000, "wall_seconds": 39.62, "per_second": 126.2,
 "status_codes": {"201": 483, "202": 34, "402": 87, "409": 4396},
 "retried": 0, "latency_ms": {"p50": 1061.0, "p95": 3777.0, "p99": 5661.7}}
```

**Invariant check** after the load:

```json
{"initial_units": 1461, "sold": 1245, "reserved": 0, "available": 216,
 "orders": {"CONFIRMED": 501, "FAILED": 16, "PAYMENT_DECLINED": 87}}

PASS: all invariants hold and the system is drained
```

Every one of the 1,245 sellable units was sold, and not one more. `initial_units`
includes the 216 units of safety stock, and `available` ends at **exactly 216**:
the safety stock, untouched. The 501 confirmed orders are the 483 confirmed
straight away plus 18 of the 34 "unknown" payments that the reconciler found
had been charged; the other 16 were never charged and were failed safely.

**Chaos run:**

```
killed app1 with SIGKILL while it held {"leased_orders": 80, "unfinished_requests": 92}
restarted app1 20s later
5000 checkouts · 486 confirmed · 88 declined · 20 unknown · 4406 out of stock · 102 retried
invariants right after the load: PASS
PASS: drained with every invariant holding, 302s after the kill
```

**Allocation benchmark:**

```json
{"greedy": {"split_rate": 0.9725, "avg_shipments": 3.256, "avg_distance_km": 26.29},
 "ours":   {"split_rate": 0.6085, "avg_shipments": 1.617, "avg_distance_km": 23.28},
 "ours_exact_share": 1.0,
 "orders_with_fewer_shipments_than_greedy": 1750,
 "orders_with_more_shipments_than_greedy": 0,
 "allocator_ms": {"p50": 0.192, "p99": 1.325, "max": 5.258}}

PASS: split-shipment rate 60.9% vs greedy baseline 97.2%
```

Fewer shipments also meant **less** total distance here: sending each line
from its own nearest store adds up to more kilometres than one or two
well-chosen nodes.

---

## 14. Challenges along the way

**1. The load test was slower than the system it was testing.**
The first 5,000-checkout run managed only about 20 requests per second, with a
p50 of 6.4 seconds. Rather than guessing, each layer was measured in turn:

- Docker port forwarding wasn't the cause: the same speed from inside the Docker network.
- nginx wasn't the cause: the same speed calling a replica directly.
- During the run the **app and database were almost idle**, while **the load client sat at 98% CPU**.

A single Python process can't drive hundreds of open connections. Spreading the
load over several client processes took the run **from 243 s to 32 s**, with no
change to the engine.

**2. Slow tests on Windows.** The test suite took 130 seconds. The cause:
`localhost` tried IPv6 first, while Docker only listened on IPv4, so every new
database connection waited for the IPv6 attempt to fail. Connecting to
`127.0.0.1` directly cut it to under 20 seconds.

**3. A pruning rule that sounded safe but wasn't.** The first idea was "drop a
node if a nearer node has at least as much of every item". It fails when two
half-stocked nodes are both needed for one line: dropping either makes the
order impossible. The rule was tightened to "drop it only if a nearer node can
ship its lines **in full**", and a dedicated test pins the case down.

**4. Holds orphaned by a crash.** If a replica dies after reserving a cart but
before checkout begins, there is no order to recover, only a hold. It returns
through normal expiry after 5 minutes. That is why the chaos run drains in about
300 seconds rather than a few, and it still fits the brief's 6-minute window.

**5. Telling "not charged" apart from "not charged yet".** Straight after a
timeout, the provider having no record doesn't prove the card wasn't charged;
the request may still be on its way. The engine waits 10 seconds, then
**voids** the key at the provider before releasing stock, so a charge that
arrives late is refused instead of leaving a customer charged for a failed order.

---

## 15. Configuration

### Engine (environment variables on `app1` / `app2`)

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `postgresql://inventory:inventory@127.0.0.1:5432/inventory` | Postgres connection |
| `PAYMENT_URL` | `http://127.0.0.1:9000` | Payment provider |
| `REPLICA_ID` | `local` | Name of this replica (used as the lease owner) |
| `HOLD_SECONDS` | `300` | How long a reservation holds stock |
| `LEASE_SECONDS` | `10` | How long a replica owns an order before others may take over |
| `PAYMENT_TIMEOUT_SECONDS` | `2.0` | When a charge counts as "unknown" |
| `UNKNOWN_GRACE_SECONDS` | `10` | How long "no record" is trusted as "maybe still arriving" |
| `UNKNOWN_DEADLINE_SECONDS` | `90` | When an unresolved payment is given up on |
| `WORKER_INTERVAL_SECONDS` | `1.0` | How often idle background jobs look for work |
| `POOL_MAX_SIZE` | `20` | Database connections per replica |
| `CRASH_AT` | *(unset)* | Demo only: `after_charge` or `after_payment` makes the replica kill itself at that point |

### Mock payment provider

| Variable | Default | Meaning |
|---|---|---|
| `DECLINE_RATE` | `0.15` | Share of charges declined |
| `TIMEOUT_RATE` | `0.05` | Share of charges that time out |
| `TIMEOUT_DELAY_SECONDS` | `5.0` | How long a timed-out charge hangs |

These can also be changed while running, and an outcome can be forced:

```bash
curl -X POST localhost:9000/control -H "Content-Type: application/json" -d '{"force":"decline"}'
curl -X POST localhost:9000/control -H "Content-Type: application/json" -d '{"force":""}'   # back to random
```

### Docker Compose

| Variable | Default | Meaning |
|---|---|---|
| `HTTP_PORT` | `8080` | Port nginx listens on |
| `POSTGRES_PORT` | `5432` | Local port for Postgres |
| `APP1_CRASH_AT` | *(unset)* | Sets `CRASH_AT` on `app1` only, to watch `app2` recover its orders |

---

## 16. Project layout

```
omnichannel-inventory-aptos/
├── src/
│   └── omni_inventory/                the engine
│       ├── allocation/
│       │   ├── allocator.py           exact bounded search, plus the greedy baseline
│       │   ├── explain.py             the "why this node" explanation
│       │   └── geo.py                 distance between two points
│       ├── inventory/
│       │   ├── reserve.py             read stock, plan nodes, hold them, with retry
│       │   └── stock.py               conditional holds, release, sell, expiry sweep
│       ├── api.py                     HTTP endpoints and request validation
│       ├── checkout.py                checkout saga, crash recovery, payment reconciliation
│       ├── config.py                  settings from environment variables
│       ├── db.py                      database pool and transaction helpers
│       ├── idempotency.py             Idempotency-Key handling
│       ├── main.py                    app start-up
│       ├── payment.py                 payment provider client (timeouts become UNKNOWN)
│       ├── services.py                wiring of the components
│       └── workers.py                 sweeper, recovery and reconciler loops
├── db/
│   └── migrations/
│       └── 001_schema.sql             tables, constraints and indexes
├── deployment/
│   └── nginx.conf                     load balancer for the two replicas
├── harness/
│   ├── mock_payment/                  mock payment provider (its own container)
│   ├── seed.py                        sample data generator
│   ├── load.py                        concurrent checkout load
│   ├── check_invariants.py            stock and order consistency checks
│   ├── replay.py                      idempotent replay check
│   ├── chaos.py                       kill -9 a replica mid-run
│   └── alloc_benchmark.py             allocation against the greedy baseline
├── tests/
│   ├── unit/                          tests that need no database
│   └── integration/                   tests against PostgreSQL with two replicas
├── docs/
│   └── DETAILS.md                     this document
├── .github/
│   └── workflows/
│       └── ci.yml                     lint, tests and full-stack check on every push
├── Dockerfile                         app image (runs as a non-root user)
├── docker-compose.yml                 the whole system
├── pyproject.toml                     package and tool settings
├── requirements.txt                   runtime dependencies
└── requirements-dev.txt               test and lint dependencies
```

---

## 17. With another week

1. **Sharded counters for hot SKUs.** Split a hot `(node, sku)` row into several rows, reserve from a random one, and measure the throughput gain with the flash-sale load.
2. **Automatic refunds** for voided and unresolved payments, recorded in an outbox table so they survive crashes.
3. **Re-plan allocation at checkout**, moving holds to better nodes if any freed up.
4. **Metrics and tracing:** request rates, time per saga step, lock waits and reconciler backlog, to see exactly where time goes under load.
5. **PostgreSQL high availability**, with a streaming standby and connection pooling.
6. **Expire old idempotency records** after a set retention period.
7. **Automated cloud deployment** from the CI pipeline.

---

## 18. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `docker compose up` fails with "port is already allocated" | Another Postgres or app is using 5432 or 8080 | Stop it, or set `POSTGRES_PORT=5433` / `HTTP_PORT=8081` |
| Tests are skipped with "PostgreSQL not reachable" | The stack isn't running | `docker compose up -d` first |
| Tests or harness are very slow on Windows | `localhost` resolving to IPv6 | Use `127.0.0.1` in any URL you set |
| `harness.load` can't find `initial_stock.json` | Seed hasn't been run | `python -m harness.seed` |
| Invariant check says units are still reserved | The reconciler or sweeper hasn't finished yet | Wait 20 s after a load (or up to 6 minutes after a chaos run) and run it again |
| Replica doesn't come back after `docker compose kill` | Compose treats a manual kill as a deliberate stop | `docker compose start app1` |
| `Cannot connect to the Docker daemon` | Docker Desktop isn't running | Start Docker Desktop and wait until it says running |
| `python` not found, or the wrong version, on Windows | Several Pythons installed | Use `py -3.11` in place of `python` when creating the environment |
| PowerShell won't run `Activate.ps1` | Script execution is disabled | `Set-ExecutionPolicy -Scope Process Bypass`, then activate again |
| `ModuleNotFoundError: harness` or `omni_inventory` | Not in the project folder, or environment not active | `cd` into the folder with `docker-compose.yml` and activate `.venv` |
| First `docker compose up` is slow | Docker is downloading base images | Only the first time; later starts take seconds |
| A checkout returns `402` or `202` unexpectedly | The mock provider declines 15% and times out 5% on purpose | Expected; force an outcome with `/control` (see Evaluating the solution) |

