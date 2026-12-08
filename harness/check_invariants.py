"""Checks the brief's invariants straight from the database after (or during) a run.

  * stock is conserved: for every SKU and node, sold + reserved + available
    equals the seeded amount, and none of the three goes negative
  * the counters agree with the records behind them: reserved matches the
    active holds and sold matches the consumed ones, line by line
  * no node dips into its safety stock
  * every confirmed order has a consumed reservation and vice versa, and every
    declined or failed order gave its stock back
  * with --expect-drained (the "after 6 minutes" check): nothing is reserved,
    no hold is still open and no order is stuck mid-checkout

Exits with status 1 and lists every violation if anything is wrong.

    python -m harness.check_invariants --expect-drained
"""

import argparse
import json
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

DEFAULT_DATABASE_URL = "postgresql://inventory:inventory@127.0.0.1:5432/inventory"
DEFAULT_SNAPSHOT = Path(__file__).parent / "out" / "initial_stock.json"
IN_FLIGHT_ORDERS = ("PAYMENT_PENDING", "PAYMENT_UNKNOWN", "PAID")


def find_violations(conn: psycopg.Connection, snapshot: dict, expect_drained: bool) -> list[str]:
    """Every broken invariant, described in a line each; an empty list means all is well."""
    return [
        *_conservation(conn, snapshot),
        *_counters_match_records(conn),
        *_safety_stock(conn),
        *_orders_match_reservations(conn),
        *(_drained(conn) if expect_drained else []),
    ]


def summary(conn: psycopg.Connection, snapshot: dict) -> dict:
    """Headline numbers for the report."""
    totals = conn.execute(
        """
        SELECT COALESCE(SUM(sold), 0) AS sold, COALESCE(SUM(reserved), 0) AS reserved,
               COALESCE(SUM(on_hand - reserved - sold), 0) AS available
        FROM stock
        """
    ).fetchone()
    orders = conn.execute(
        "SELECT status, COUNT(*) AS n FROM orders GROUP BY status ORDER BY status"
    )
    return {
        "initial_units": sum(row["on_hand"] for row in snapshot["stock"]),
        **{key: int(value) for key, value in totals.items()},
        "orders": {row["status"]: row["n"] for row in orders.fetchall()},
    }


def _conservation(conn: psycopg.Connection, snapshot: dict) -> list[str]:
    seeded = {(row["node_id"], row["sku"]): row["on_hand"] for row in snapshot["stock"]}
    rows = conn.execute(
        "SELECT node_id, sku, on_hand, reserved, sold, on_hand - reserved - sold AS available "
        "FROM stock"
    ).fetchall()
    current = {(row["node_id"], row["sku"]): row for row in rows}
    problems = [
        f"stock row {node}/{sku} from the seed is missing"
        for node, sku in seeded.keys() - current.keys()
    ]
    problems += [
        f"stock row {node}/{sku} was not in the seed"
        for node, sku in current.keys() - seeded.keys()
    ]
    for key, row in current.items():
        if key not in seeded:
            continue
        node, sku = key
        if row["sold"] + row["reserved"] + row["available"] != seeded[key]:
            problems.append(
                f"{node}/{sku}: sold {row['sold']} + reserved {row['reserved']} + available "
                f"{row['available']} != initial {seeded[key]}"
            )
        if min(row["sold"], row["reserved"], row["available"]) < 0:
            problems.append(f"{node}/{sku}: a counter went negative {dict(row)}")
    return problems


def _counters_match_records(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute(
        """
        SELECT s.node_id, s.sku, s.reserved, s.sold,
               COALESCE(SUM(l.qty) FILTER (WHERE r.status IN ('HELD', 'CHECKING_OUT')), 0) AS held,
               COALESCE(SUM(l.qty) FILTER (WHERE r.status = 'CONSUMED'), 0) AS consumed
        FROM stock s
        LEFT JOIN reservation_lines l ON l.node_id = s.node_id AND l.sku = s.sku
        LEFT JOIN reservations r ON r.id = l.reservation_id
        GROUP BY s.node_id, s.sku, s.reserved, s.sold
        """
    ).fetchall()
    problems = []
    for row in rows:
        where = f"{row['node_id']}/{row['sku']}"
        if row["reserved"] != row["held"]:
            problems.append(
                f"{where}: reserved {row['reserved']} but open holds add up to {row['held']}"
            )
        if row["sold"] != row["consumed"]:
            problems.append(
                f"{where}: sold {row['sold']} but consumed holds add up to {row['consumed']}"
            )
    return problems


def _safety_stock(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute(
        """
        SELECT node_id, sku, on_hand, reserved, sold, safety_stock FROM stock
        WHERE reserved + sold > GREATEST(on_hand - safety_stock, 0)
        """
    ).fetchall()
    return [
        f"{row['node_id']}/{row['sku']}: {row['reserved'] + row['sold']} units committed eats into "
        f"safety stock {row['safety_stock']} (on hand {row['on_hand']})"
        for row in rows
    ]


def _orders_match_reservations(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute(
        """
        SELECT o.id, o.status AS order_status, r.status AS reservation_status
        FROM orders o JOIN reservations r ON r.id = o.reservation_id
        WHERE (o.status = 'CONFIRMED') <> (r.status = 'CONSUMED')
           OR (o.status IN ('PAYMENT_DECLINED', 'FAILED') AND r.status <> 'RELEASED')
           OR (o.status IN ('PAYMENT_PENDING', 'PAYMENT_UNKNOWN', 'PAID')
               AND r.status <> 'CHECKING_OUT')
        """
    ).fetchall()
    problems = [
        f"order {row['id']} is {row['order_status']} but its reservation is "
        f"{row['reservation_status']}"
        for row in rows
    ]
    orphans = conn.execute(
        """
        SELECT r.id, r.status FROM reservations r
        LEFT JOIN orders o ON o.reservation_id = r.id
        WHERE o.id IS NULL AND r.status IN ('CHECKING_OUT', 'CONSUMED')
        """
    ).fetchall()
    problems += [f"reservation {row['id']} is {row['status']} with no order" for row in orphans]
    return problems


def _drained(conn: psycopg.Connection) -> list[str]:
    reserved = conn.execute("SELECT COALESCE(SUM(reserved), 0) AS n FROM stock").fetchone()["n"]
    open_holds = conn.execute(
        "SELECT COUNT(*) AS n FROM reservations WHERE status IN ('HELD', 'CHECKING_OUT')"
    ).fetchone()["n"]
    stuck = conn.execute(
        "SELECT status, COUNT(*) AS n FROM orders WHERE status = ANY(%s) GROUP BY status",
        (list(IN_FLIGHT_ORDERS),),
    ).fetchall()
    problems = []
    if reserved:
        problems.append(f"{reserved} units are still reserved")
    if open_holds:
        problems.append(f"{open_holds} reservations are still open")
    problems += [f"{row['n']} orders are still {row['status']}" for row in stuck]
    return problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=DEFAULT_DATABASE_URL)
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--expect-drained", action="store_true")
    args = parser.parse_args()

    snapshot = json.loads(args.snapshot.read_text())
    with psycopg.connect(args.database_url, row_factory=dict_row) as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        violations = find_violations(conn, snapshot, args.expect_drained)
        numbers = summary(conn, snapshot)

    print(json.dumps(numbers, indent=2))
    if violations:
        print(f"\nFAIL: {len(violations)} invariant violation(s)")
        for line in violations:
            print(f"  - {line}")
        sys.exit(1)
    print(
        "\nPASS: all invariants hold"
        + (" and the system is drained" if args.expect_drained else "")
    )


if __name__ == "__main__":
    main()
