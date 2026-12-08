"""Zero oversell when two replicas race for the same stock."""

import asyncio
import random

from tests.integration.conftest import checkout_body


async def test_last_unit_race_across_two_replicas(db, replicas, provider):
    """From the brief: last unit, two shoppers on different replicas; one 201, one 409."""
    db.node("W1", 10)
    db.stock("W1", "B", 1)
    first, second = await replicas("app1"), await replicas("app2")

    responses = await asyncio.gather(
        first.client.post(
            "/checkout", json=checkout_body(("B", 1)), headers={"Idempotency-Key": "a"}
        ),
        second.client.post(
            "/checkout", json=checkout_body(("B", 1)), headers={"Idempotency-Key": "b"}
        ),
    )

    assert sorted(r.status_code for r in responses) == [201, 409]
    assert db.counters("W1", "B") == {"available": 0, "reserved": 0, "sold": 1}
    db.assert_stock_invariant()


async def test_flash_sale_never_oversells_any_node(db, replicas, provider):
    """300 shoppers checking out at once for scarce stock spread over several nodes."""
    rng = random.Random(11)
    skus = [f"SKU{i}" for i in range(5)]
    for n in range(6):
        db.node(f"N{n}", 5 + 10 * n, kind="STORE" if n % 2 else "WAREHOUSE")
        for sku in skus:
            if rng.random() < 0.7:
                db.stock(f"N{n}", sku, rng.randint(0, 6), safety_stock=rng.randint(0, 2))
    total_sellable = db.scalar("SELECT SUM(GREATEST(on_hand - safety_stock, 0)) FROM stock")
    first, second = await replicas("app1"), await replicas("app2")

    async def shopper(i: int):
        lines = [(sku, rng.randint(1, 2)) for sku in rng.sample(skus, rng.randint(1, 2))]
        client = (first if i % 2 else second).client
        return await client.post(
            "/checkout", json=checkout_body(*lines), headers={"Idempotency-Key": f"k{i}"}
        )

    responses = await asyncio.gather(*(shopper(i) for i in range(300)))

    assert {r.status_code for r in responses} <= {201, 409}
    sold = db.scalar("SELECT SUM(sold) FROM stock")
    assert 0 < sold <= total_sellable
    assert db.scalar("SELECT SUM(reserved) FROM stock") == 0
    assert db.scalar("SELECT COUNT(*) FROM orders WHERE status = 'CONFIRMED'") == sum(
        r.status_code == 201 for r in responses
    )
    db.assert_stock_invariant()
