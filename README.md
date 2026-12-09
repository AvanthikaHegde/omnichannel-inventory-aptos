# Omnichannel Inventory Reservation and Allocation

A backend service that reserves stock, takes payment and chooses which warehouse
or store ships each order, for a retailer selling online from 5 warehouses and
200 stores.

**Why.** During flash sales, the retailer's old system sold units it didn't
have, split orders into three or four parcels, and left stock locked by
abandoned carts for hours.

**How.**
- Every stock change is a single conditional row update in PostgreSQL, so two
  application replicas can never sell the same unit, and no global lock is needed.
- Checkout runs as a crash-safe saga: each step is saved before the next, and
  each failure has a matching undo.
- Every write accepts an idempotency key, so a retried request never creates a
  second order or a second charge.
- An exact, time-bounded search chooses the fewest shipments, then the shortest
  distance, while leaving each store's safety stock untouched.

## Results

| Check | Result |
|---|---|
| 5,000 concurrent checkouts on ~1,200 units | **0 oversold**: 1,245 of 1,245 sellable units sold, safety stock untouched |
| 500 replayed idempotency keys | 500 of 500 identical responses, 0 new orders |
| `kill -9` on one replica mid-run | Other replica finished its 80 in-flight orders; all holds released in 302 s (limit 360 s) |
| Split-shipment rate | **60.9%**, against 97.2% for nearest-node greedy (2,000 orders) |
| Automated tests | 373 passing, run on every push |

## Tech stack

| Area | Technology |
|---|---|
| Language and API | Python 3.11, FastAPI, Uvicorn |
| Database | PostgreSQL 16 (psycopg 3, async connection pool) |
| Load balancing | nginx, in front of two application replicas |
| Packaging | Docker, Docker Compose |
| Testing and CI | pytest, Ruff, GitHub Actions |

## Getting started

### Prerequisites

- [Docker Desktop](https://www.docker.com/products/docker-desktop/), running, with Docker Compose v2
- [Git](https://git-scm.com/)
- [Python 3.11+](https://www.python.org/downloads/), only for the tests and evaluation scripts
- Free ports: `8080`, `5432` and `9000`

### 1. Clone the repository

```bash
git clone https://github.com/AvanthikaHegde/omnichannel-inventory-aptos.git
cd omnichannel-inventory-aptos
```

### 2. Start the application

```bash
docker compose up -d --build --wait
```

This starts PostgreSQL, a mock payment provider, two application replicas and
nginx. The API is served at **http://localhost:8080**. The first build takes a
few minutes.

Check that it's running:

```bash
curl localhost:8080/healthz
# {"status":"ok","replica":"app1"}   (repeat it, and app2 answers too)
```

### 3. Install the evaluation tools

```bash
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pip install -e .
```

### 4. Load sample data and place an order

```bash
python -m harness.seed

curl -X POST localhost:8080/checkout \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: my-first-order" \
  -d '{"lines":[{"sku":"SKU01","qty":1}],"ship_to":{"lat":12.97,"lon":77.59}}'
```

The response is `201` with `"status":"CONFIRMED"` and the node that ships the
order. Send the same request again and you get the same order back, not a new
one.

The mock payment provider declines about 15% of charges and times out about 5%
on purpose, so a `402` or `202` answer is expected from time to time.

### 5. Stop

```bash
docker compose down        # add -v to also delete the database
```

## Deploying to a cloud server (AWS EC2)

The same Docker Compose setup runs unchanged on any Linux server with Docker.
These steps use AWS EC2.

1. **Launch an instance.** Ubuntu 24.04, at least 2 vCPUs and 4 GB of memory
   (for example `t3.medium`). In its security group, allow inbound SSH (22)
   and HTTP on port 8080, ideally from your own IP address only.
2. **Install Docker, then start the application:**
   ```bash
   ssh ubuntu@<ec2-public-ip>
   curl -fsSL https://get.docker.com | sudo sh
   sudo usermod -aG docker $USER && newgrp docker
   git clone https://github.com/AvanthikaHegde/omnichannel-inventory-aptos.git
   cd omnichannel-inventory-aptos
   docker compose up -d --build --wait
   ```
3. **Check it from your machine:**
   ```bash
   curl http://<ec2-public-ip>:8080/healthz
   ```
   To serve on port 80 instead, start it with `HTTP_PORT=80 docker compose up -d`
   and open port 80 in the security group.

Only nginx is reachable from outside. PostgreSQL (5432) and the mock payment
provider (9000) listen on the server itself only.

To run the evaluation scripts from your own machine against the server, forward
both ports over SSH. Stop any local copy of the stack first, so the ports are free:

```bash
ssh -N -L 8080:localhost:8080 -L 5432:localhost:5432 ubuntu@<ec2-public-ip>
```

All scripts then work unchanged in a second terminal, except `harness.chaos`.
It controls the containers itself, so run it on the server.

## Usage

| Endpoint | Purpose |
|---|---|
| `POST /reservations` | Hold a cart's items for 5 minutes |
| `POST /checkout` | Check out a reservation, or reserve and check out in one call |
| `GET /orders/{id}` | Order status; poll it after a `202` (payment unknown) |
| `GET /orders/{id}/allocation/explain` | Why each node was chosen or rejected |
| `GET /stock/{sku}` | Stock levels for one product at every node |

Both `POST` endpoints require an `Idempotency-Key` header. Request formats,
status codes and order states are described in the
[API reference](docs/DETAILS.md#6-using-the-api).

## Evaluating the solution

With the application running and the evaluation tools installed, run these in
order. Each script prints `PASS` or `FAIL`.

```bash
python -m harness.seed                                # reset to the starting stock
python -m harness.load --checkouts 5000               # flash sale: 5,000 concurrent checkouts
python -m harness.check_invariants --expect-drained   # no oversell, safety stock intact (wait ~20 s after the load)
python -m harness.replay --sample 500                 # idempotent replays
python -m harness.seed && python -m harness.chaos     # kill -9 a replica mid-run (about 6 minutes)
python -m harness.alloc_benchmark                     # split-shipment rate against greedy
```

To run the automated tests (the application must be running, because the tests
use its database):

```bash
pytest tests -q
```

## Known limits

- **One PostgreSQL instance.** It is the single source of truth and a single
  point of failure; there is no standby or automatic failover.
- **Very popular items queue on a single row.** Every reservation of one item at
  one node waits on the same row lock. It stays correct, but caps throughput for
  extremely hot SKUs. Hot-SKU sharding (Level 3) was left out on purpose.
- **Unresolved payments need manual follow-up.** If a payment can't be confirmed
  or voided within 90 s, stock is released and the order is flagged
  `payment_unresolved_refund_required`; nothing issues the refund automatically.
- **Holds orphaned by a crash take up to 5 minutes to return**, because there is
  no order yet to recover, only the hold.
- **Allocation is planned per order, at reservation time,** using straight-line
  distance. Orders are not re-planned at checkout or planned together.
- **Not production-hardened:** no authentication or rate limiting, a mock payment
  provider that keeps its state in memory, and idempotency records that are never
  cleaned up.

## Project structure

```
omnichannel-inventory-aptos/
├── src/omni_inventory/       application code
│   ├── allocation/           node selection and its explanation
│   ├── inventory/            stock holds, releases and the reserve flow
│   ├── api.py                HTTP endpoints
│   ├── checkout.py           checkout saga and crash recovery
│   └── idempotency.py        Idempotency-Key handling
├── db/migrations/            PostgreSQL schema
├── deployment/               nginx configuration
├── harness/                  sample data, mock payment provider, load and check scripts
├── tests/
│   ├── unit/                 tests that need no database
│   └── integration/          tests against PostgreSQL with two replicas
├── docs/                     design document and implementation details
├── Dockerfile
└── docker-compose.yml
```

## Implementation details

The [design document](docs/design.pdf) gives the assumptions, component
diagram, data model, consistency model, failure handling and what was left out,
in three pages.

The [implementation details](docs/DETAILS.md) cover:

- the design decisions, with their trade-offs, assumptions and scope
- how oversell prevention, the checkout saga, payment "unknown" and idempotency work
- the allocation algorithm and why it beats greedy
- failure handling, test coverage and measured results
- configuration, known limits and troubleshooting

## Contributing

1. Create a branch from `main`.
2. Before pushing, check formatting, linting and tests:
   ```bash
   ruff format --check src tests harness
   ruff check src tests harness
   pytest tests -q
   ```
3. Open a pull request. GitHub Actions runs the same checks and starts the full
   Docker stack.
