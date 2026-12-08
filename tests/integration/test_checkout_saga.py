"""Checkout saga: undo on decline, unknown payments, and recovering after a crash."""

import pytest

from omni_inventory.workers import reconcile_once, recover_once
from tests.integration.conftest import checkout_body, reservation_body
from tests.integration.fakes import SimulatedCrash


@pytest.fixture
def one_node(db):
    db.node("W1", 10)
    db.stock("W1", "A", 10)


async def test_happy_path_sells_the_held_units(one_node, db, replicas):
    replica = await replicas("app1")

    response = await replica.client.post(
        "/checkout", json=checkout_body(("A", 2)), headers={"Idempotency-Key": "k1"}
    )

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "CONFIRMED"
    assert body["shipments"] == [{"node_id": "W1", "lines": [{"sku": "A", "qty": 2}]}]
    assert db.counters("W1", "A") == {"available": 8, "reserved": 0, "sold": 2}


async def test_decline_releases_exactly_what_was_held(one_node, db, replicas, provider):
    """From the brief: a decline releases the hold, allocates nothing, ends PAYMENT_DECLINED."""
    provider.outcome = "decline"
    replica = await replicas("app1")

    response = await replica.client.post(
        "/checkout", json=checkout_body(("A", 3)), headers={"Idempotency-Key": "k1"}
    )

    assert response.status_code == 402
    assert response.json()["status"] == "PAYMENT_DECLINED"
    assert db.counters("W1", "A") == {"available": 10, "reserved": 0, "sold": 0}
    assert db.scalar("SELECT status FROM reservations") == "RELEASED"
    db.assert_stock_invariant()


async def test_unknown_payment_keeps_stock_held_until_reconciled(one_node, db, replicas, provider):
    """From the brief: a timeout keeps stock held; once the charge is confirmed, so is the order."""
    provider.outcome = "timeout_charged"
    replica = await replicas("app1")

    response = await replica.client.post(
        "/checkout", json=checkout_body(("A", 2)), headers={"Idempotency-Key": "k1"}
    )

    assert response.status_code == 202
    assert response.json()["status"] == "PAYMENT_UNKNOWN"
    assert db.counters("W1", "A")["reserved"] == 2

    db.conn.execute("UPDATE orders SET next_check_at = now()")
    assert await reconcile_once(replica.services) == 1

    order = db.order(response.json()["order_id"])
    assert order["status"] == "CONFIRMED"
    assert db.counters("W1", "A") == {"available": 8, "reserved": 0, "sold": 2}
    assert provider.charge_calls[str(order["id"])] == 1


async def test_unknown_payment_that_never_charged_is_voided_and_released(
    one_node, db, replicas, provider
):
    """Never charged: void it at the provider, release the stock and fail the order."""
    provider.outcome = "timeout_lost"
    replica = await replicas("app1")
    response = await replica.client.post(
        "/checkout", json=checkout_body(("A", 2)), headers={"Idempotency-Key": "k1"}
    )
    order_id = response.json()["order_id"]

    db.conn.execute("UPDATE orders SET next_check_at = now()")
    await reconcile_once(replica.services)

    order = db.order(order_id)
    assert (order["status"], order["failure_reason"]) == ("FAILED", "payment_not_charged")
    assert provider.charges[order_id] == "voided"
    assert db.counters("W1", "A") == {"available": 10, "reserved": 0, "sold": 0}

    replay = await replica.client.post(
        "/checkout", json=checkout_body(("A", 2)), headers={"Idempotency-Key": "k1"}
    )
    assert replay.status_code == 202
    assert replay.text == response.text


async def test_unknown_payment_waits_while_the_provider_is_unsure(one_node, db, replicas, provider):
    """Inside the grace period a missing charge may still be on its way, so check again later."""
    provider.outcome = "timeout_lost"
    replica = await replicas("app1", unknown_grace_seconds=60)
    response = await replica.client.post(
        "/checkout", json=checkout_body(("A", 1)), headers={"Idempotency-Key": "k1"}
    )

    db.conn.execute("UPDATE orders SET next_check_at = now()")
    await reconcile_once(replica.services)

    order = db.order(response.json()["order_id"])
    assert order["status"] == "PAYMENT_UNKNOWN"
    assert order["next_check_at"] is not None
    assert db.counters("W1", "A")["reserved"] == 1


async def test_crash_after_payment_is_finished_by_the_other_replica(
    one_node, db, replicas, provider
):
    """From the brief: app1 dies after payment but before allocation, and app2 finishes it."""
    crashing = await replicas("app1", crash_hook=_crash_at("after_payment"))
    survivor = await replicas("app2")
    reserved = await crashing.client.post(
        "/reservations", json=reservation_body("c", ("A", 4)), headers={"Idempotency-Key": "r1"}
    )
    lease = await crashing.services.saga.begin(reserved.json()["reservation_id"])

    with pytest.raises(SimulatedCrash):
        await crashing.services.saga.run(lease)
    assert db.order(lease.order_id)["status"] == "PAID"
    assert await recover_once(survivor.services) == 0

    db.conn.execute("UPDATE orders SET lease_until = now() - interval '1 second'")
    assert await recover_once(survivor.services) == 1

    order = db.order(lease.order_id)
    assert order["status"] == "CONFIRMED"
    assert db.counters("W1", "A") == {"available": 6, "reserved": 0, "sold": 4}
    assert provider.charge_calls[str(lease.order_id)] == 1
    db.assert_stock_invariant()


async def test_crash_between_charge_and_record_never_charges_twice(
    one_node, db, replicas, provider
):
    """Resuming sends the charge again with the same key; the provider returns the first result."""
    crashing = await replicas("app1", crash_hook=_crash_at("after_charge"))
    survivor = await replicas("app2")
    reserved = await crashing.client.post(
        "/reservations", json=reservation_body("c", ("A", 1)), headers={"Idempotency-Key": "r1"}
    )
    lease = await crashing.services.saga.begin(reserved.json()["reservation_id"])

    with pytest.raises(SimulatedCrash):
        await crashing.services.saga.run(lease)
    db.conn.execute("UPDATE orders SET lease_until = now() - interval '1 second'")
    await recover_once(survivor.services)

    assert db.order(lease.order_id)["status"] == "CONFIRMED"
    assert provider.charge_calls[str(lease.order_id)] == 2
    assert list(provider.charges.values()) == ["approved"]


async def test_stale_owner_cannot_overwrite_progress_after_takeover(
    one_node, db, replicas, provider
):
    """Once another replica takes over the lease, anything the old owner tries is ignored."""
    stale = await replicas("app1")
    fresh = await replicas("app2")
    reserved = await stale.client.post(
        "/reservations", json=reservation_body("c", ("A", 1)), headers={"Idempotency-Key": "r1"}
    )
    old_lease = await stale.services.saga.begin(reserved.json()["reservation_id"])
    db.conn.execute("UPDATE orders SET lease_until = now() - interval '1 second'")
    await recover_once(fresh.services)

    await stale.services.saga.run(old_lease)

    order = db.order(old_lease.order_id)
    assert order["status"] == "CONFIRMED"
    assert provider.charge_calls[str(old_lease.order_id)] == 1
    db.assert_stock_invariant()


def _crash_at(point: str):
    def hook(reached: str) -> None:
        if reached == point:
            raise SimulatedCrash(point)

    return hook
