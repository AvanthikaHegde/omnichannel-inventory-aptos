"""Allocator tests: examples from the brief, line splitting, safe pruning, brute-force checks."""

import random
from itertools import combinations

import pytest

from omni_inventory.allocation import Problem, allocate, coverage_greedy, nearest_node_greedy
from omni_inventory.inventory.reserve import build_problem


def test_one_far_shipment_beats_two_near_ones():
    """From the brief: W2 alone at 40 km beats W1 + S7 at 15 km, since that's two shipments."""
    problem = Problem(
        demand={"A": 1, "B": 1, "C": 1},
        distance_km={"W1": 10, "S7": 5, "W2": 40},
        sellable={"W1": {"A": 5, "B": 5}, "S7": {"C": 5}, "W2": {"A": 5, "B": 5, "C": 5}},
    )
    plan = allocate(problem)
    assert plan.shipments == {"W2": {"A": 1, "B": 1, "C": 1}}
    assert plan.exact

    greedy = nearest_node_greedy(problem)
    assert sorted(greedy.shipments) == ["S7", "W1"]


def test_ties_on_shipments_go_to_shorter_distance():
    problem = Problem(
        demand={"A": 2},
        distance_km={"FAR": 30, "NEAR": 12, "MID": 20},
        sellable={"FAR": {"A": 2}, "NEAR": {"A": 2}, "MID": {"A": 2}},
    )
    assert allocate(problem).shipments == {"NEAR": {"A": 2}}


def test_a_line_splits_when_no_node_has_the_full_quantity():
    problem = Problem(
        demand={"A": 5},
        distance_km={"N1": 1, "N2": 2, "N3": 3},
        sellable={"N1": {"A": 2}, "N2": {"A": 2}, "N3": {"A": 3}},
    )
    plan = allocate(problem)
    assert plan.shipment_count == 2
    assert plan.shipments == {"N1": {"A": 2}, "N3": {"A": 3}}


def test_equal_partial_nodes_are_not_pruned_as_dominated():
    """Two nodes with one unit each must both stay in play when the order needs two."""
    problem = Problem(
        demand={"A": 2},
        distance_km={"X": 1, "Y": 2},
        sellable={"X": {"A": 1}, "Y": {"A": 1}},
    )
    plan = allocate(problem)
    assert plan.shipments == {"X": {"A": 1}, "Y": {"A": 1}}
    assert plan.dominated_by == {}


def test_node_covered_in_full_by_a_nearer_node_is_dominated():
    problem = Problem(
        demand={"A": 1, "B": 1},
        distance_km={"NEAR": 5, "FAR": 9},
        sellable={"NEAR": {"A": 3, "B": 3}, "FAR": {"A": 1}},
    )
    plan = allocate(problem)
    assert plan.dominated_by == {"FAR": "NEAR"}


def test_returns_none_when_total_stock_is_short():
    problem = Problem(
        demand={"A": 4},
        distance_km={"N1": 1, "N2": 2},
        sellable={"N1": {"A": 2}, "N2": {"A": 1}},
    )
    assert allocate(problem) is None


def test_exhausted_budget_still_returns_a_valid_plan():
    problem = _random_problem(random.Random(7), nodes=40, skus=6)
    plan = allocate(problem, max_expansions=3)
    assert plan is not None
    assert not plan.exact
    _assert_valid(problem, plan)


def test_safety_stock_is_not_sellable_online():
    """From the brief: S7 holds 3 of A but keeps 2 back, so an order for 2 goes elsewhere."""
    rows = [
        {"node_id": "S7", "sku": "A", "lat": 0.0, "lon": 0.05, "free": 3, "sellable": 1},
        {"node_id": "W1", "sku": "A", "lat": 0.0, "lon": 0.3, "free": 10, "sellable": 10},
    ]
    problem, _ = build_problem(rows, {"A": 2}, (0.0, 0.0))
    assert problem.sellable["S7"] == {"A": 1}
    assert allocate(problem).shipments == {"W1": {"A": 2}}


def test_units_fully_inside_safety_stock_are_reported_as_held_back():
    rows = [{"node_id": "S1", "sku": "A", "lat": 0.0, "lon": 0.1, "free": 2, "sellable": 0}]
    problem, held_back = build_problem(rows, {"A": 1}, (0.0, 0.0))
    assert "S1" not in problem.sellable
    assert held_back == {"S1": {"A": 2}}


@pytest.mark.parametrize("seed", range(150))
def test_matches_brute_force_optimum(seed):
    problem = _random_problem(random.Random(seed), nodes=8, skus=4)
    plan = allocate(problem)
    best = _brute_force(problem)
    if best is None:
        assert plan is None
        return
    _assert_valid(problem, plan)
    assert plan.exact
    assert (plan.shipment_count, plan.total_distance_km) == best


@pytest.mark.parametrize("seed", range(150))
def test_never_more_shipments_than_either_greedy(seed):
    problem = _random_problem(random.Random(1000 + seed), nodes=12, skus=5)
    plan = allocate(problem)
    if plan is None:
        return
    for baseline in (nearest_node_greedy(problem), coverage_greedy(problem)):
        assert plan.shipment_count <= baseline.shipment_count


def test_same_input_gives_the_same_plan_every_time():
    problem = _random_problem(random.Random(42), nodes=15, skus=5)
    first = allocate(problem)
    assert all(allocate(problem) == first for _ in range(50))


def _random_problem(rng: random.Random, nodes: int, skus: int) -> Problem:
    sku_ids = [f"S{i}" for i in range(skus)]
    demand = {sku: rng.randint(1, 3) for sku in rng.sample(sku_ids, rng.randint(1, skus))}
    node_ids = [f"N{i}" for i in range(nodes)]
    sellable = {
        node: {sku: rng.randint(1, 4) for sku in sku_ids if rng.random() < 0.45}
        for node in node_ids
    }
    return Problem(
        demand=demand,
        distance_km={node: float(rng.randint(1, 200)) for node in node_ids},
        sellable={node: supply for node, supply in sellable.items() if supply},
    )


def _brute_force(problem: Problem) -> tuple[int, float] | None:
    nodes = list(problem.sellable)
    for size in range(1, len(nodes) + 1):
        distances = [
            round(sum(problem.distance_km[n] for n in combo), 3)
            for combo in combinations(nodes, size)
            if all(
                sum(problem.sellable[n].get(sku, 0) for n in combo) >= qty
                for sku, qty in problem.demand.items()
            )
        ]
        if distances:
            return size, min(distances)
    return None


def _assert_valid(problem: Problem, plan) -> None:
    for sku, qty in problem.demand.items():
        assert sum(units.get(sku, 0) for units in plan.shipments.values()) == qty
    for node, units in plan.shipments.items():
        assert units
        for sku, qty in units.items():
            assert 0 < qty <= problem.sellable[node][sku]
