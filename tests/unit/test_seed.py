"""The harness data generator gives the flash-sale shape from the brief, the same way every time."""

from collections import Counter

from harness.seed import build_dataset, sellable_units


def test_same_seed_gives_the_same_data():
    assert build_dataset(7) == build_dataset(7)
    assert build_dataset(7) != build_dataset(8)


def test_matches_the_brief_five_warehouses_two_hundred_stores_fifty_skus():
    dataset = build_dataset(7)
    kinds = Counter(kind for _, kind, _, _ in dataset["nodes"])
    assert kinds == {"WAREHOUSE": 5, "STORE": 200}
    assert len(dataset["skus"]) == 50


def test_about_twelve_hundred_units_are_sellable_online():
    for seed in range(20):
        assert 1050 <= sellable_units(build_dataset(seed)) <= 1350


def test_safety_stock_never_exceeds_what_is_on_hand():
    for _, _, on_hand, safety in build_dataset(7)["stock"]:
        assert 0 <= safety <= on_hand


def test_every_sku_is_split_across_several_nodes():
    """Spread-out stock is what makes split shipments, and so the allocator, matter."""
    nodes_per_sku = Counter(sku for _, sku, _, _ in build_dataset(7)["stock"])
    assert min(nodes_per_sku.values()) >= 6


def test_each_node_and_sku_appears_once():
    keys = [(node, sku) for node, sku, _, _ in build_dataset(7)["stock"]]
    assert len(keys) == len(set(keys))
