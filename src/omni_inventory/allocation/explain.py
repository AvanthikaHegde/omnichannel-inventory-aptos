"""Turn a plan into the stored explanation behind GET /orders/{id}/allocation/explain."""

from omni_inventory.allocation.allocator import Plan, Problem, nearest_node_greedy

OBJECTIVE = "fewest shipments, then shortest total distance"


def explain(problem: Problem, plan: Plan, held_back_by_safety: dict[str, dict[str, int]]) -> dict:
    """Chosen shipments, the decision for every node holding free stock, and the greedy baseline."""
    baseline = nearest_node_greedy(problem)
    nodes = sorted(
        set(problem.sellable) | set(held_back_by_safety),
        key=lambda node: (problem.distance_km[node], node),
    )
    return {
        "objective": OBJECTIVE,
        "shipment_count": plan.shipment_count,
        "total_distance_km": plan.total_distance_km,
        "exact": plan.exact,
        "search_expansions": plan.expansions,
        "shipments": [
            {
                "node_id": node,
                "distance_km": problem.distance_km[node],
                "lines": [{"sku": sku, "qty": qty} for sku, qty in sorted(units.items())],
            }
            for node, units in plan.shipments.items()
        ],
        "nodes": [_decision(node, problem, plan, held_back_by_safety) for node in nodes],
        "greedy_baseline": None
        if baseline is None
        else {
            "shipment_count": baseline.shipment_count,
            "total_distance_km": baseline.total_distance_km,
            "nodes": sorted(baseline.shipments),
        },
    }


def _decision(
    node: str, problem: Problem, plan: Plan, held_back_by_safety: dict[str, dict[str, int]]
) -> dict:
    """Why one node was used or passed over."""
    entry = {
        "node_id": node,
        "distance_km": problem.distance_km[node],
        "sellable": dict(sorted(problem.sellable.get(node, {}).items())),
    }
    if node in plan.shipments:
        return entry | {"decision": "chosen", "reason": "part of the best plan"}
    if node in plan.dominated_by:
        return entry | {
            "decision": "rejected",
            "reason": f"dominated_by:{plan.dominated_by[node]}",
            "detail": "a node no farther away ships every line this node could serve in full",
        }
    if node not in problem.sellable:
        return entry | {
            "decision": "rejected",
            "reason": "safety_stock",
            "detail": f"free units {held_back_by_safety[node]} are all safety stock",
        }
    return entry | {
        "decision": "rejected",
        "reason": "not_in_best_plan",
        "detail": f"using it needs more shipments or more distance than "
        f"{plan.shipment_count} shipment(s), {plan.total_distance_km} km",
    }
