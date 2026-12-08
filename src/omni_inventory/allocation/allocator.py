"""Picks fulfilment nodes for an order: fewest shipments first, then shortest distance.

Only the set of nodes affects the cost, so the search works over node sets. It
tries every set of size 1, then size 2, and so on; the first size that covers
the order is the fewest shipments possible. Within that size, nodes are tried
nearest first, and a branch is dropped as soon as it can no longer beat the
best distance so far or can no longer cover the order.

Before searching, a node is skipped when a node no farther away can ship, in
full, every line it could help with. Swapping one for the other never costs an
extra shipment or extra distance, so skipping it is safe.

The worst case is C(n, k) sets, so each call is capped at max_expansions steps
or time_limit_ms. If the cap is hit, the best plan found so far comes back
with exact=False, or the coverage-greedy plan if nothing was found yet.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from itertools import accumulate

Supply = dict[str, int]


@dataclass(frozen=True)
class Problem:
    """What to ship, how far away each node is, and what each node can sell online."""

    demand: dict[str, int]
    distance_km: dict[str, float]
    sellable: dict[str, Supply]


@dataclass(frozen=True)
class Plan:
    """How many units each node ships, plus a few notes on how the plan was found."""

    shipments: dict[str, Supply]
    total_distance_km: float
    exact: bool
    expansions: int = 0
    dominated_by: dict[str, str] = field(default_factory=dict)

    @property
    def shipment_count(self) -> int:
        return len(self.shipments)


class _BudgetSpent(Exception):
    """Stops the search once it runs out of steps or time."""


def allocate(
    problem: Problem, max_expansions: int = 50_000, time_limit_ms: float = 20.0
) -> Plan | None:
    """Best plan within the budget, or None if all nodes together can't cover the order."""
    capped = _cap_to_demand(problem)
    if not _covers(_sum_supplies(capped.values()), problem.demand):
        return None

    by_distance = sorted(capped, key=lambda node: (problem.distance_km[node], node))
    dominated_by = _dominated_nodes(by_distance, capped, problem.demand)
    candidates = [node for node in by_distance if node not in dominated_by]

    search = _SetSearch(problem, capped, candidates, max_expansions, time_limit_ms)
    chosen, exact = search.run()
    if chosen is None:
        fallback = coverage_greedy(problem)
        return replace(fallback, expansions=search.expansions, dominated_by=dominated_by)
    return _fill(problem, chosen, exact, search.expansions, dominated_by)


def coverage_greedy(problem: Problem) -> Plan | None:
    """Keeps picking the node that covers the most of what's left, nearest first on ties."""
    remaining = dict(problem.demand)
    chosen: list[str] = []
    nodes = sorted(problem.sellable, key=lambda node: (problem.distance_km[node], node))
    while any(remaining.values()):
        best, best_units = None, 0
        for node in nodes:
            if node in chosen:
                continue
            units = sum(
                min(qty, problem.sellable[node].get(sku, 0)) for sku, qty in remaining.items()
            )
            if units > best_units:
                best, best_units = node, units
        if best is None:
            return None
        chosen.append(best)
        for sku in remaining:
            remaining[sku] -= min(remaining[sku], problem.sellable[best].get(sku, 0))
    return _fill(problem, chosen, exact=False)


def nearest_node_greedy(problem: Problem) -> Plan | None:
    """The naive baseline: fill each line from its closest nodes, one line at a time."""
    shipments: dict[str, Supply] = {}
    for sku in sorted(problem.demand):
        needed = problem.demand[sku]
        holders = sorted(
            (node for node, supply in problem.sellable.items() if supply.get(sku, 0) > 0),
            key=lambda node: (problem.distance_km[node], node),
        )
        for node in holders:
            if needed == 0:
                break
            take = min(needed, problem.sellable[node][sku])
            shipments.setdefault(node, {})[sku] = take
            needed -= take
        if needed:
            return None
    total = sum(problem.distance_km[node] for node in shipments)
    return Plan(shipments, round(total, 3), exact=False)


class _SetSearch:
    """Tries node sets of growing size, cutting branches that can't win on distance."""

    def __init__(
        self,
        problem: Problem,
        capped: dict[str, Supply],
        candidates: list[str],
        max_expansions: int,
        time_limit_ms: float,
    ) -> None:
        self.demand = problem.demand
        self.nodes = candidates
        self.distance = [problem.distance_km[node] for node in candidates]
        self.supply = [capped[node] for node in candidates]
        self.distance_prefix = [0.0, *accumulate(self.distance)]
        self.supply_suffix = self._suffix_supplies()
        self.max_expansions = max_expansions
        self.deadline = time.perf_counter() + time_limit_ms / 1000
        self.expansions = 0
        self.best: list[int] | None = None
        self.best_distance = float("inf")

    def run(self) -> tuple[list[str] | None, bool]:
        """Returns the chosen nodes and whether the search finished within its budget."""
        try:
            for size in range(1, len(self.nodes) + 1):
                self._extend(size, 0, [], {}, 0.0)
                if self.best is not None:
                    return self._chosen(), True
        except _BudgetSpent:
            return self._chosen(), False
        return None, True

    def _extend(
        self, size: int, start: int, picked: list[int], covered: Supply, distance: float
    ) -> None:
        """Adds nodes from position start onwards until the set reaches the target size."""
        self._tick()
        missing = size - len(picked)
        if missing == 0:
            if distance < self.best_distance and _covers(covered, self.demand):
                self.best, self.best_distance = list(picked), distance
            return
        for i in range(start, len(self.nodes) - missing + 1):
            lower_bound = distance + self.distance_prefix[i + missing] - self.distance_prefix[i]
            if lower_bound >= self.best_distance:
                break
            if not _covers(_add(covered, self.supply_suffix[i]), self.demand):
                break
            picked.append(i)
            self._extend(
                size, i + 1, picked, _add(covered, self.supply[i]), distance + self.distance[i]
            )
            picked.pop()

    def _tick(self) -> None:
        self.expansions += 1
        if self.expansions > self.max_expansions or time.perf_counter() > self.deadline:
            raise _BudgetSpent

    def _chosen(self) -> list[str] | None:
        return None if self.best is None else [self.nodes[i] for i in self.best]

    def _suffix_supplies(self) -> list[Supply]:
        suffix: list[Supply] = [{}]
        for supply in reversed(self.supply):
            suffix.append(_add(suffix[-1], supply))
        return suffix[::-1]


def _cap_to_demand(problem: Problem) -> dict[str, Supply]:
    """Drops SKUs that aren't in the order and caps each node at the quantity ordered."""
    capped: dict[str, Supply] = {}
    for node, supply in problem.sellable.items():
        useful = {
            sku: min(qty, problem.demand[sku])
            for sku, qty in supply.items()
            if sku in problem.demand and qty > 0
        }
        if useful:
            capped[node] = useful
    return capped


def _dominated_nodes(
    by_distance: list[str], capped: dict[str, Supply], demand: dict[str, int]
) -> dict[str, str]:
    """Finds nodes a nearer node can fully replace, and notes which node replaces them."""
    dominated: dict[str, str] = {}
    for position, node in enumerate(by_distance):
        for other in by_distance[:position]:
            if other in dominated:
                continue
            if all(capped[other].get(sku, 0) == demand[sku] for sku in capped[node]):
                dominated[node] = other
                break
    return dominated


def _fill(
    problem: Problem,
    chosen: list[str],
    exact: bool,
    expansions: int = 0,
    dominated_by: dict[str, str] | None = None,
) -> Plan:
    """Splits the order across the chosen nodes, nearest first, dropping any left unused."""
    remaining = dict(problem.demand)
    shipments: dict[str, Supply] = {}
    for node in sorted(chosen, key=lambda n: (problem.distance_km[n], n)):
        for sku in sorted(remaining):
            take = min(remaining[sku], problem.sellable[node].get(sku, 0))
            if take > 0:
                shipments.setdefault(node, {})[sku] = take
                remaining[sku] -= take
    total = sum(problem.distance_km[node] for node in shipments)
    return Plan(shipments, round(total, 3), exact, expansions, dominated_by or {})


def _add(a: Supply, b: Supply) -> Supply:
    merged = dict(a)
    for sku, qty in b.items():
        merged[sku] = merged.get(sku, 0) + qty
    return merged


def _sum_supplies(supplies) -> Supply:
    total: Supply = {}
    for supply in supplies:
        total = _add(total, supply)
    return total


def _covers(supply: Supply, demand: dict[str, int]) -> bool:
    return all(supply.get(sku, 0) >= qty for sku, qty in demand.items())
