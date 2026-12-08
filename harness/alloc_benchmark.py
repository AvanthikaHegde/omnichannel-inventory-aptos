"""Allocation benchmark: our allocator against the naive greedy on the same orders.

Uses the seeded network (5 warehouses, 200 stores, real safety stock) and a set
of random multi-line orders shipped to random addresses in the city. Each order
is planned twice on exactly the same input: once by nearest-node-per-line greedy
and once by our allocator. Prints the split-shipment rate (orders needing more
than one shipment), average shipments and distance, and allocator latency.

Exits with status 1 unless our split rate is strictly below greedy's.

    python -m harness.alloc_benchmark --orders 2000
"""

import argparse
import json
import random
import sys
import time

from harness.seed import CITY_CENTRE, build_dataset
from omni_inventory.allocation import Plan, allocate, nearest_node_greedy
from omni_inventory.inventory.reserve import build_problem


def stock_rows(dataset: dict) -> list[dict]:
    """The seeded stock in the shape the reserve path reads from the database."""
    location = {node_id: (lat, lon) for node_id, _, lat, lon in dataset["nodes"]}
    return [
        {
            "node_id": node,
            "sku": sku,
            "lat": location[node][0],
            "lon": location[node][1],
            "free": on_hand,
            "sellable": on_hand - safety,
        }
        for node, sku, on_hand, safety in dataset["stock"]
    ]


def make_orders(skus: list[str], count: int, seed: int) -> list[tuple[dict, tuple]]:
    """Orders of 2-4 distinct SKUs, 1-2 units each, to a random address in the city."""
    rng = random.Random(seed)
    orders = []
    for _ in range(count):
        demand = {sku: rng.randint(1, 2) for sku in rng.sample(skus, rng.randint(2, 4))}
        ship_to = (
            CITY_CENTRE[0] + rng.uniform(-0.15, 0.15),
            CITY_CENTRE[1] + rng.uniform(-0.15, 0.15),
        )
        orders.append((demand, ship_to))
    return orders


def benchmark(dataset: dict, orders: list[tuple[dict, tuple]]) -> dict:
    """Plans every order with both strategies and summarises the comparison."""
    rows = stock_rows(dataset)
    greedy_plans: list[Plan] = []
    our_plans: list[Plan] = []
    latencies = []
    for demand, ship_to in orders:
        relevant = [row for row in rows if row["sku"] in demand]
        problem, _ = build_problem(relevant, demand, ship_to)
        greedy = nearest_node_greedy(problem)
        started = time.perf_counter()
        ours = allocate(problem)
        latencies.append(time.perf_counter() - started)
        if greedy is None or ours is None:
            continue
        greedy_plans.append(greedy)
        our_plans.append(ours)

    latencies.sort()
    return {
        "orders": len(orders),
        "plannable": len(our_plans),
        "greedy": _describe(greedy_plans),
        "ours": _describe(our_plans),
        "ours_exact_share": round(sum(p.exact for p in our_plans) / max(len(our_plans), 1), 4),
        "orders_with_fewer_shipments_than_greedy": sum(
            o.shipment_count < g.shipment_count
            for o, g in zip(our_plans, greedy_plans, strict=True)
        ),
        "orders_with_more_shipments_than_greedy": sum(
            o.shipment_count > g.shipment_count
            for o, g in zip(our_plans, greedy_plans, strict=True)
        ),
        "allocator_ms": {
            "p50": round(latencies[len(latencies) // 2] * 1000, 3) if latencies else 0.0,
            "p99": round(latencies[int(len(latencies) * 0.99)] * 1000, 3) if latencies else 0.0,
            "max": round(latencies[-1] * 1000, 3) if latencies else 0.0,
        },
    }


def _describe(plans: list[Plan]) -> dict:
    count = max(len(plans), 1)
    return {
        "split_rate": round(sum(plan.shipment_count > 1 for plan in plans) / count, 4),
        "avg_shipments": round(sum(plan.shipment_count for plan in plans) / count, 3),
        "avg_distance_km": round(sum(plan.total_distance_km for plan in plans) / count, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--orders", type=int, default=2000)
    parser.add_argument("--network-seed", type=int, default=7)
    parser.add_argument("--orders-seed", type=int, default=11)
    args = parser.parse_args()

    dataset = build_dataset(args.network_seed)
    skus = [sku for sku, _ in dataset["skus"]]
    result = benchmark(dataset, make_orders(skus, args.orders, args.orders_seed))
    print(json.dumps(result, indent=2))

    if result["ours"]["split_rate"] >= result["greedy"]["split_rate"]:
        print("\nFAIL: split-shipment rate is not below the greedy baseline")
        sys.exit(1)
    print(
        f"\nPASS: split-shipment rate {result['ours']['split_rate']:.1%} "
        f"vs greedy baseline {result['greedy']['split_rate']:.1%}"
    )


if __name__ == "__main__":
    main()
