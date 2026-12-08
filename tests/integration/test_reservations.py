"""Holds, expiry without an API call, node choice and safety stock, all through the API."""

from omni_inventory.workers import sweep_once
from tests.integration.conftest import reservation_body


async def test_hold_then_expiry_returns_stock_without_an_api_call(db, replicas):
    """From the brief: 10 at W1, hold 3 gives 7 free and 3 held; after expiry, back to 10 and 0."""
    db.node("W1", 10)
    db.stock("W1", "A", 10)
    replica = await replicas("app1")

    response = await replica.client.post(
        "/reservations",
        json=reservation_body("cart-1", ("A", 3)),
        headers={"Idempotency-Key": "r1"},
    )
    assert response.status_code == 201
    assert db.counters("W1", "A") == {"available": 7, "reserved": 3, "sold": 0}

    db.conn.execute("UPDATE reservations SET expires_at = now() - interval '1 second'")
    assert await sweep_once(replica.services) == 1

    assert db.counters("W1", "A") == {"available": 10, "reserved": 0, "sold": 0}
    assert db.scalar("SELECT status FROM reservations") == "RELEASED"
    db.assert_stock_invariant()


async def test_sweeper_leaves_reservations_that_are_checking_out(db, replicas):
    db.node("W1", 10)
    db.stock("W1", "A", 5)
    replica = await replicas("app1")
    await replica.client.post(
        "/reservations", json=reservation_body("c", ("A", 2)), headers={"Idempotency-Key": "r1"}
    )
    db.conn.execute(
        "UPDATE reservations SET status = 'CHECKING_OUT', expires_at = now() - interval '1 minute'"
    )

    assert await sweep_once(replica.services) == 0
    assert db.counters("W1", "A")["reserved"] == 2


async def test_two_replicas_sweeping_together_release_each_hold_once(db, replicas):
    db.node("W1", 10)
    db.stock("W1", "A", 100)
    first, second = await replicas("app1"), await replicas("app2")
    for i in range(40):
        await first.client.post(
            "/reservations",
            json=reservation_body(f"c{i}", ("A", 1)),
            headers={"Idempotency-Key": f"r{i}"},
        )
    db.conn.execute("UPDATE reservations SET expires_at = now() - interval '1 second'")

    released = 0
    while True:
        batch = await sweep_once(first.services) + await sweep_once(second.services)
        if batch == 0:
            break
        released += batch

    assert released == 40
    assert db.counters("W1", "A") == {"available": 100, "reserved": 0, "sold": 0}


async def test_fewest_shipments_beats_nearest_node(db, replicas):
    """From the brief: W1 (10 km) has A, B; S7 (5 km) has C; W2 (40 km) has all, so ship from W2."""
    db.node("W1", 10)
    db.node("S7", 5, kind="STORE")
    db.node("W2", 40)
    for node, skus in {"W1": "AB", "S7": "C", "W2": "ABC"}.items():
        for sku in skus:
            db.stock(node, sku, 5)
    replica = await replicas("app1")

    response = await replica.client.post(
        "/reservations",
        json=reservation_body("c", ("A", 1), ("B", 1), ("C", 1)),
        headers={"Idempotency-Key": "r1"},
    )

    assert response.status_code == 201
    assert {line["node_id"] for line in response.json()["lines"]} == {"W2"}


async def test_safety_stock_pushes_the_order_to_another_node(db, replicas):
    """From the brief: S7 has 3 of A but keeps 2 as safety stock, so 2 units come from elsewhere."""
    db.node("S7", 5, kind="STORE")
    db.node("W1", 30)
    db.stock("S7", "A", 3, safety_stock=2)
    db.stock("W1", "A", 10)
    replica = await replicas("app1")

    response = await replica.client.post(
        "/reservations", json=reservation_body("c", ("A", 2)), headers={"Idempotency-Key": "r1"}
    )

    assert [line["node_id"] for line in response.json()["lines"]] == ["W1"]
    assert db.counters("S7", "A")["reserved"] == 0


async def test_safety_stock_is_never_sold_online(db, replicas):
    db.node("S7", 5, kind="STORE")
    db.stock("S7", "A", 3, safety_stock=2)
    replica = await replicas("app1")

    first = await replica.client.post(
        "/reservations", json=reservation_body("c1", ("A", 1)), headers={"Idempotency-Key": "r1"}
    )
    second = await replica.client.post(
        "/reservations", json=reservation_body("c2", ("A", 1)), headers={"Idempotency-Key": "r2"}
    )

    assert (first.status_code, second.status_code) == (201, 409)
    assert second.json() == {"error": "OUT_OF_STOCK"}


async def test_allocation_explanation_names_the_rejected_nodes(db, replicas, provider):
    db.node("W1", 10)
    db.node("S7", 5, kind="STORE")
    db.node("W2", 40)
    for node, skus in {"W1": "AB", "S7": "C", "W2": "ABC"}.items():
        for sku in skus:
            db.stock(node, sku, 5)
    replica = await replicas("app1")
    order = await replica.client.post(
        "/checkout",
        json={"lines": [{"sku": s, "qty": 1} for s in "ABC"], "ship_to": {"lat": 0, "lon": 0}},
        headers={"Idempotency-Key": "k1"},
    )

    explained = await replica.client.get(f"/orders/{order.json()['order_id']}/allocation/explain")
    body = explained.json()

    decisions = {node["node_id"]: node["decision"] for node in body["nodes"]}
    assert decisions == {"S7": "rejected", "W1": "rejected", "W2": "chosen"}
    assert body["shipment_count"] == 1
    assert body["greedy_baseline"]["shipment_count"] == 2
