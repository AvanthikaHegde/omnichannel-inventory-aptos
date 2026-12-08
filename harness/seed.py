"""Seeds a flash-sale data set: 5 warehouses, 200 stores and 50 scarce SKUs.

Warehouses sit around the edge of the city and stores are spread across it.
Each SKU is stocked in a couple of warehouses and a handful of stores, and
stores keep some safety stock that online orders can't touch. With the
defaults this comes to roughly 1,200 units sellable online, as in the brief.

The run wipes all tables first, then saves the starting stock to
harness/out/initial_stock.json so the invariant checker can compare against it.

    python -m harness.seed --seed 7
"""

import argparse
import json
import math
import random
from pathlib import Path

import psycopg

DEFAULT_DATABASE_URL = "postgresql://inventory:inventory@127.0.0.1:5432/inventory"
OUT_DIR = Path(__file__).parent / "out"
CITY_CENTRE = (12.9716, 77.5946)
TABLES = "idempotency_keys, orders, reservation_lines, reservations, stock, skus, nodes"


def build_dataset(seed: int, warehouses: int = 5, stores: int = 200, skus: int = 50) -> dict:
    """The nodes, SKUs and stock rows for one seed, with nothing written anywhere yet."""
    rng = random.Random(seed)
    nodes = [
        (f"W{i}", "WAREHOUSE", *_near(rng, CITY_CENTRE, 0.12, 0.25))
        for i in range(1, warehouses + 1)
    ]
    nodes += [
        (f"S{i:03d}", "STORE", *_near(rng, CITY_CENTRE, 0.0, 0.18)) for i in range(1, stores + 1)
    ]
    warehouse_ids = [node[0] for node in nodes if node[1] == "WAREHOUSE"]
    store_ids = [node[0] for node in nodes if node[1] == "STORE"]

    sku_rows = [(f"SKU{i:02d}", rng.randrange(999, 9999, 100)) for i in range(1, skus + 1)]
    stock_rows = []
    for sku, _ in sku_rows:
        for node in rng.sample(warehouse_ids, 2):
            stock_rows.append((node, sku, rng.randint(5, 10), 0))
        for node in rng.sample(store_ids, rng.randint(4, 7)):
            on_hand = rng.randint(1, 4)
            stock_rows.append((node, sku, on_hand, rng.randint(0, min(2, on_hand))))
    return {"nodes": nodes, "skus": sku_rows, "stock": stock_rows}


def sellable_units(dataset: dict) -> int:
    return sum(max(on_hand - safety, 0) for _, _, on_hand, safety in dataset["stock"])


def load(database_url: str, dataset: dict) -> None:
    """Wipes every table and loads the data set in one transaction."""
    with psycopg.connect(database_url) as conn, conn.cursor() as cur:
        cur.execute(f"TRUNCATE {TABLES} CASCADE")
        cur.executemany(
            "INSERT INTO nodes (id, kind, lat, lon) VALUES (%s, %s, %s, %s)", dataset["nodes"]
        )
        cur.executemany("INSERT INTO skus (sku, price_minor) VALUES (%s, %s)", dataset["skus"])
        cur.executemany(
            "INSERT INTO stock (node_id, sku, on_hand, safety_stock) VALUES (%s, %s, %s, %s)",
            dataset["stock"],
        )


def save_snapshot(dataset: dict, seed: int) -> Path:
    """Writes the starting stock where the invariant checker will look for it."""
    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / "initial_stock.json"
    snapshot = {
        "seed": seed,
        "sellable_units": sellable_units(dataset),
        "stock": [
            {"node_id": node, "sku": sku, "on_hand": on_hand, "safety_stock": safety}
            for node, sku, on_hand, safety in dataset["stock"]
        ],
    }
    path.write_text(json.dumps(snapshot, indent=2))
    return path


def _near(rng: random.Random, centre: tuple[float, float], min_deg: float, max_deg: float):
    """A random point in a ring around the centre, roughly min_deg to max_deg away."""
    angle = rng.uniform(0, 2 * math.pi)
    radius = rng.uniform(min_deg, max_deg)
    return (
        round(centre[0] + radius * math.sin(angle), 6),
        round(centre[1] + radius * math.cos(angle), 6),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=DEFAULT_DATABASE_URL)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    dataset = build_dataset(args.seed)
    load(args.database_url, dataset)
    path = save_snapshot(dataset, args.seed)
    print(
        f"seeded {len(dataset['nodes'])} nodes, {len(dataset['skus'])} SKUs, "
        f"{len(dataset['stock'])} stock rows, {sellable_units(dataset)} units sellable online"
    )
    print(f"snapshot written to {path}")


if __name__ == "__main__":
    main()
