"""Idempotency-Key: each key runs once and retries get identical answers, on both replicas."""

import asyncio

import pytest

from tests.integration.conftest import checkout_body, reservation_body


@pytest.fixture
def stocked(db):
    db.node("W1", 10)
    db.stock("W1", "A", 50)


async def test_retry_while_first_call_runs_gets_the_same_order(stocked, db, replicas, provider):
    """From the brief: k-77 retried mid-flight gets the same order, and only one order exists."""
    provider.delay_seconds = 0.5
    first, second = await replicas("app1"), await replicas("app2")
    body = checkout_body(("A", 1))

    original, retry = await asyncio.gather(
        first.client.post("/checkout", json=body, headers={"Idempotency-Key": "k-77"}),
        second.client.post("/checkout", json=body, headers={"Idempotency-Key": "k-77"}),
    )

    assert original.status_code == retry.status_code == 201
    assert original.text == retry.text
    assert db.scalar("SELECT COUNT(*) FROM orders") == 1
    assert db.counters("W1", "A")["sold"] == 1


async def test_replays_return_identical_bytes_and_create_nothing(stocked, db, replicas, provider):
    replica = await replicas("app1")
    originals = {}
    for i in range(20):
        provider.outcome = "decline" if i % 4 == 0 else "approve"
        response = await replica.client.post(
            "/checkout", json=checkout_body(("A", 1)), headers={"Idempotency-Key": f"k{i}"}
        )
        originals[f"k{i}"] = (response.status_code, response.text)
    orders_before = db.scalar("SELECT COUNT(*) FROM orders")
    provider.outcome = "approve"

    for key, (code, text) in originals.items():
        replay = await replica.client.post(
            "/checkout", json=checkout_body(("A", 1)), headers={"Idempotency-Key": key}
        )
        assert (replay.status_code, replay.text) == (code, text)

    assert db.scalar("SELECT COUNT(*) FROM orders") == orders_before
    db.assert_stock_invariant()


async def test_out_of_stock_answers_are_replayed_too(db, replicas):
    db.node("W1", 10)
    db.stock("W1", "A", 1)
    replica = await replicas("app1")
    headers = {"Idempotency-Key": "k1"}

    first = await replica.client.post("/checkout", json=checkout_body(("A", 2)), headers=headers)
    db.conn.execute("UPDATE stock SET on_hand = 10")
    replay = await replica.client.post("/checkout", json=checkout_body(("A", 2)), headers=headers)

    assert first.status_code == replay.status_code == 409
    assert db.scalar("SELECT COUNT(*) FROM orders") == 0


async def test_same_key_with_a_different_body_is_rejected(stocked, replicas):
    replica = await replicas("app1")
    headers = {"Idempotency-Key": "k1"}
    await replica.client.post("/checkout", json=checkout_body(("A", 1)), headers=headers)

    response = await replica.client.post("/checkout", json=checkout_body(("A", 2)), headers=headers)

    assert response.status_code == 422
    assert response.json() == {"error": "IDEMPOTENCY_KEY_REUSED"}


async def test_writes_without_a_key_are_refused(stocked, db, replicas):
    replica = await replicas("app1")

    response = await replica.client.post("/reservations", json=reservation_body("c", ("A", 1)))

    assert response.status_code == 400
    assert db.scalar("SELECT COUNT(*) FROM reservations") == 0


async def test_crashed_owner_with_an_order_is_answered_by_saga_recovery(
    stocked, db, replicas, provider
):
    """The key is linked to the order, so whichever replica finishes the saga saves the answer."""
    replica = await replicas("app1")
    reserved = await replica.client.post(
        "/reservations", json=reservation_body("c", ("A", 1)), headers={"Idempotency-Key": "r1"}
    )
    reservation_id = reserved.json()["reservation_id"]
    db.conn.execute(
        """
        INSERT INTO idempotency_keys (key, scope, request_hash, status, owner, locked_until)
        VALUES ('k1', 'POST /checkout', 'x', 'IN_PROGRESS', 'dead', now())
        """
    )
    lease = await replica.services.saga.begin(reservation_id, "k1")
    await replica.services.saga.run(lease)

    row = db.conn.execute("SELECT status, response_code FROM idempotency_keys WHERE key = 'k1'")
    assert row.fetchone() == {"status": "DONE", "response_code": 201}
