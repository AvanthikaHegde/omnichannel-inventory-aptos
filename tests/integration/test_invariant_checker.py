"""The invariant checker passes on honest data and catches each kind of corruption we plant."""

import pytest

from harness.check_invariants import find_violations, summary
from tests.integration.conftest import checkout_body, reservation_body


@pytest.fixture
async def after_some_orders(db, replicas, provider):
    """Two nodes, a confirmed order, a declined one and a hold still open."""
    db.node("W1", 10)
    db.node("S1", 3, kind="STORE")
    db.stock("W1", "A", 10)
    db.stock("S1", "A", 3, safety_stock=1)
    replica = await replicas("app1")
    await replica.client.post(
        "/checkout", json=checkout_body(("A", 2)), headers={"Idempotency-Key": "ok"}
    )
    provider.outcome = "decline"
    await replica.client.post(
        "/checkout", json=checkout_body(("A", 1)), headers={"Idempotency-Key": "no"}
    )
    await replica.client.post(
        "/reservations", json=reservation_body("cart", ("A", 1)), headers={"Idempotency-Key": "h"}
    )
    return {"stock": db.conn.execute("SELECT node_id, sku, on_hand FROM stock").fetchall()}


def test_honest_data_passes(db, after_some_orders):
    assert find_violations(db.conn, after_some_orders, expect_drained=False) == []


def test_summary_adds_up(db, after_some_orders):
    numbers = summary(db.conn, after_some_orders)
    assert numbers["initial_units"] == 13
    assert numbers["sold"] + numbers["reserved"] + numbers["available"] == 13
    assert numbers["orders"] == {"CONFIRMED": 1, "PAYMENT_DECLINED": 1}


def test_open_hold_fails_only_the_drained_check(db, after_some_orders):
    assert find_violations(db.conn, after_some_orders, expect_drained=False) == []
    drained = find_violations(db.conn, after_some_orders, expect_drained=True)
    assert drained == ["1 units are still reserved", "1 reservations are still open"]


def test_sold_counter_without_a_consumed_hold_is_caught(db, after_some_orders):
    db.conn.execute("UPDATE stock SET sold = sold + 1 WHERE node_id = 'W1'")
    problems = find_violations(db.conn, after_some_orders, expect_drained=False)
    assert any(line.startswith("W1/A: sold") and "consumed holds" in line for line in problems)


def test_reserved_counter_drifting_from_the_holds_is_caught(db, after_some_orders):
    db.conn.execute("UPDATE stock SET reserved = 0")
    problems = find_violations(db.conn, after_some_orders, expect_drained=False)
    assert any("reserved 0 but open holds add up to 1" in line for line in problems)


def test_stock_appearing_from_nowhere_breaks_conservation(db, after_some_orders):
    db.conn.execute("UPDATE stock SET on_hand = on_hand + 5 WHERE node_id = 'W1'")
    problems = find_violations(db.conn, after_some_orders, expect_drained=False)
    assert any("!= initial 10" in line for line in problems)


def test_eating_into_safety_stock_is_caught(db, after_some_orders):
    """The CHECK constraint normally blocks this, so drop it to plant the bug."""
    db.conn.execute("ALTER TABLE stock DROP CONSTRAINT stock_no_oversell")
    try:
        db.conn.execute("UPDATE stock SET reserved = 3 WHERE node_id = 'S1'")
        db.conn.execute(
            """
            UPDATE reservation_lines SET node_id = 'S1', qty = 3
            WHERE reservation_id = (SELECT id FROM reservations WHERE status = 'HELD')
            """
        )
        problems = find_violations(db.conn, after_some_orders, expect_drained=False)
    finally:
        db.conn.execute("DELETE FROM reservation_lines")
        db.conn.execute("UPDATE stock SET reserved = 0, sold = 0")
        db.conn.execute(
            "ALTER TABLE stock ADD CONSTRAINT stock_no_oversell "
            "CHECK (reserved + sold <= GREATEST(on_hand - safety_stock, 0))"
        )
    assert any("eats into safety stock 1" in line for line in problems)


def test_confirmed_order_whose_stock_went_back_is_caught(db, after_some_orders):
    db.conn.execute(
        """
        UPDATE reservations SET status = 'RELEASED'
        WHERE id = (SELECT reservation_id FROM orders WHERE status = 'CONFIRMED')
        """
    )
    problems = find_violations(db.conn, after_some_orders, expect_drained=False)
    assert any("is CONFIRMED but its reservation is RELEASED" in line for line in problems)


def test_order_stuck_mid_checkout_fails_the_drained_check(db, after_some_orders):
    db.conn.execute(
        "UPDATE orders SET status = 'PAYMENT_UNKNOWN' WHERE status = 'PAYMENT_DECLINED'"
    )
    db.conn.execute("UPDATE reservations SET status = 'RELEASED' WHERE status = 'HELD'")
    db.conn.execute("UPDATE stock SET reserved = 0")
    problems = find_violations(db.conn, after_some_orders, expect_drained=True)
    assert "1 orders are still PAYMENT_UNKNOWN" in problems


def test_rows_missing_from_or_added_to_the_seed_are_caught(db, after_some_orders):
    snapshot = {"stock": [*after_some_orders["stock"], {"node_id": "W9", "sku": "A", "on_hand": 4}]}
    snapshot["stock"] = [row for row in snapshot["stock"] if row["node_id"] != "S1"]
    problems = find_violations(db.conn, snapshot, expect_drained=False)
    assert "stock row W9/A from the seed is missing" in problems
    assert "stock row S1/A was not in the seed" in problems
