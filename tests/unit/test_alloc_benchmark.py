"""Allocation benchmark: a fair comparison that our allocator wins on the harness order set."""

from harness.alloc_benchmark import benchmark, make_orders, stock_rows
from harness.seed import build_dataset


def test_stock_rows_respect_safety_stock():
    dataset = build_dataset(7)
    for row, (_, _, on_hand, safety) in zip(stock_rows(dataset), dataset["stock"], strict=True):
        assert row["free"] == on_hand
        assert row["sellable"] == on_hand - safety


def test_orders_are_fixed_by_the_seed():
    skus = [f"SKU{i:02d}" for i in range(1, 51)]
    assert make_orders(skus, 50, seed=3) == make_orders(skus, 50, seed=3)
    assert all(2 <= len(demand) <= 4 for demand, _ in make_orders(skus, 50, seed=3))


def test_beats_greedy_and_never_ships_more_often():
    dataset = build_dataset(7)
    skus = [sku for sku, _ in dataset["skus"]]

    result = benchmark(dataset, make_orders(skus, 300, seed=11))

    assert result["plannable"] > 250
    assert result["ours"]["split_rate"] < result["greedy"]["split_rate"]
    assert result["ours"]["avg_shipments"] < result["greedy"]["avg_shipments"]
    assert result["orders_with_more_shipments_than_greedy"] == 0
    assert result["ours_exact_share"] == 1.0
