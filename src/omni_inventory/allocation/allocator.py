"""Choose fulfilment nodes: fewest shipments first, then shortest total distance.

The objective depends only on which nodes ship, so the search is over node
sets. Iterative deepening on the set size k finds the fewest shipments; within
that k a depth-first search over nodes sorted by distance keeps the cheapest
set, pruning any branch whose distance lower bound is already worse or whose
remaining nodes cannot cover the demand.

Before searching, a node is dropped when a node at most as far away can ship
the full quantity of every line the first node could help with. Swapping the
dropped node for its dominator never adds a shipment or distance, so an
optimal plan without it always exists.

Cost: at worst C(n, k) sets. Each call stops after max_expansions search nodes
or time_limit_ms, returning the best plan found for the current k (exact=False)
or, if none yet, the coverage-greedy plan.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from itertools import accumulate

Supply = dict[str, int]


@dataclass(frozen=True)
class Problem:
    """Demand per SKU, distance per candidate node, and units each node may sell online."""

    demand: dict[str, int]
    distance_km: dict[str, float]
    sellable: dict[str, Supply]


@dataclass(frozen=True)
class Plan:
    """Units to ship from each node, and how the plan was found."""

    shipments: dict[str, Supply]
    total_distance_km: float
    exact: bool
    expansions: int = 0
    dominated_by: dict[str, str] = field(default_factory=dict)

    @property
    def shipment_count(self) -> int:
        return len(self.shipments)


class _BudgetSpent(Exception):
    """Raised inside the search when the expansion or time budget is used up."""


def allocate(
    problem: Problem, max_expansions: int = 50_000, time_limit_ms: float = 20.0
) -> Plan | None:
    """Optimal plan within the budget, or None when the nodes cannot cover the demand."""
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
    """Repeatedly take the node covering the most remaining units, nearer first on ties."""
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
    """Baseline: fill each line from its nearest nodes, ignoring the other lines."""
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
    """Iterative deepening over node-set size with branch-and-bound on distance."""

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
        """Return the chosen node ids and whether the search finished inside its budget."""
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
        """Add nodes from position start onward until the set has size nodes."""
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
    """Keep only ordered SKUs with stock, capped at the ordered quantity."""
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
    """Map each removable node to a nearer node that ships every one of its lines in full."""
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
    """Assign units to the chosen nodes, nearest first, and drop any node left unused."""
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
