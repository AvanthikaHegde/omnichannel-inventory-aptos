"""Reserving a cart: read the stock, plan the nodes, then hold exactly those units.

Planning happens outside any transaction. The holds are conditional, so if
another cart grabbed the stock in the meantime, the transaction rolls back and
we read, plan and try again with fresh numbers.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg.errors import DeadlockDetected
from psycopg_pool import AsyncConnectionPool

from omni_inventory.allocation import Plan, Problem, allocate
from omni_inventory.allocation.explain import explain
from omni_inventory.allocation.geo import haversine_km
from omni_inventory.db import transaction
from omni_inventory.inventory.stock import StockLine, StockMoved, insert_reservation, load_stock

MAX_ATTEMPTS = 5


class OutOfStock(Exception):
    """There isn't enough sellable stock across all nodes for this cart."""


@dataclass(frozen=True)
class Reservation:
    id: UUID
    expires_at: datetime
    lines: list[StockLine]
    plan: dict


async def reserve(
    pool: AsyncConnectionPool,
    cart_id: str,
    demand: dict[str, int],
    ship_to: tuple[float, float],
    hold_seconds: int,
) -> Reservation:
    """Holds the cart at the best nodes, trying again if another cart got there first."""
    for _ in range(MAX_ATTEMPTS):
        async with transaction(pool) as conn:
            rows = await load_stock(conn, demand)
        problem, held_back = build_problem(rows, demand, ship_to)
        plan = allocate(problem)
        if plan is None:
            raise OutOfStock(sorted(demand))
        lines = plan_lines(plan)
        explanation = explain(problem, plan, held_back)
        try:
            async with transaction(pool) as conn:
                reservation_id, expires_at = await insert_reservation(
                    conn, cart_id, lines, explanation, hold_seconds
                )
        except (StockMoved, DeadlockDetected):
            continue
        return Reservation(reservation_id, expires_at, lines, explanation)
    raise OutOfStock(sorted(demand))


def build_problem(
    rows: list[dict], demand: dict[str, int], ship_to: tuple[float, float]
) -> tuple[Problem, dict[str, dict[str, int]]]:
    """Turns a stock snapshot into allocator input, noting units kept back as safety stock."""
    distance: dict[str, float] = {}
    sellable: dict[str, dict[str, int]] = defaultdict(dict)
    held_back: dict[str, dict[str, int]] = defaultdict(dict)
    for row in rows:
        node = row["node_id"]
        distance[node] = round(haversine_km(ship_to, (row["lat"], row["lon"])), 3)
        if row["sellable"] > 0:
            sellable[node][row["sku"]] = row["sellable"]
        elif row["free"] > 0:
            held_back[node][row["sku"]] = row["free"]
    return Problem(dict(demand), distance, dict(sellable)), dict(held_back)


def plan_lines(plan: Plan) -> list[StockLine]:
    return sorted(
        StockLine(node, sku, qty)
        for node, units in plan.shipments.items()
        for sku, qty in units.items()
    )
