"""Stock levels and reservations, only ever changed through conditional row updates.

Overselling is prevented per (node_id, sku) row rather than with a table lock.
A hold is UPDATE ... WHERE sellable >= qty, so when two replicas race for the
last unit they queue on that one row and the second one updates nothing. Rows
are always touched in (node_id, sku) order, so two multi-line carts can't
deadlock each other. The stock_no_oversell CHECK constraint is a final safety net.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from omni_inventory.db import transaction


class StockMoved(Exception):
    """The stock changed between reading it and trying to hold it."""


@dataclass(frozen=True, order=True)
class StockLine:
    """Some units of one SKU at one node."""

    node_id: str
    sku: str
    qty: int


async def load_stock(conn: AsyncConnection, skus: Iterable[str]) -> list[dict]:
    """Every node carrying any of these SKUs, with its location, free and sellable units."""
    cur = await conn.execute(
        """
        SELECT s.node_id, s.sku, n.lat, n.lon,
               s.on_hand - s.reserved - s.sold AS free,
               s.on_hand - s.reserved - s.sold - s.safety_stock AS sellable
        FROM stock s
        JOIN nodes n ON n.id = s.node_id
        WHERE s.sku = ANY(%s)
        """,
        (list(skus),),
    )
    return await cur.fetchall()


async def hold(conn: AsyncConnection, lines: Sequence[StockLine]) -> None:
    """Moves units from sellable to reserved, or raises StockMoved so the caller rolls back."""
    for line in sorted(lines):
        cur = await conn.execute(
            """
            UPDATE stock SET reserved = reserved + %(qty)s
            WHERE node_id = %(node)s AND sku = %(sku)s
              AND on_hand - reserved - sold - safety_stock >= %(qty)s
            """,
            {"qty": line.qty, "node": line.node_id, "sku": line.sku},
        )
        if cur.rowcount != 1:
            raise StockMoved(line)


async def unhold(conn: AsyncConnection, lines: Sequence[StockLine]) -> None:
    """Puts reserved units back on sale."""
    for line in sorted(lines):
        await conn.execute(
            "UPDATE stock SET reserved = reserved - %s WHERE node_id = %s AND sku = %s",
            (line.qty, line.node_id, line.sku),
        )


async def sell(conn: AsyncConnection, lines: Sequence[StockLine]) -> None:
    """Turns reserved units into sold units."""
    for line in sorted(lines):
        await conn.execute(
            """
            UPDATE stock SET reserved = reserved - %s, sold = sold + %s
            WHERE node_id = %s AND sku = %s
            """,
            (line.qty, line.qty, line.node_id, line.sku),
        )


async def insert_reservation(
    conn: AsyncConnection,
    cart_id: str,
    lines: Sequence[StockLine],
    plan: dict,
    hold_seconds: int,
) -> tuple[UUID, datetime]:
    """Saves a HELD reservation and places its holds, inside the caller's transaction."""
    reservation_id = uuid4()
    cur = await conn.execute(
        """
        INSERT INTO reservations (id, cart_id, status, plan, expires_at)
        VALUES (%s, %s, 'HELD', %s, now() + make_interval(secs => %s))
        RETURNING expires_at
        """,
        (reservation_id, cart_id, Jsonb(plan), hold_seconds),
    )
    expires_at = (await cur.fetchone())["expires_at"]
    async with conn.cursor() as lines_cur:
        await lines_cur.executemany(
            """
            INSERT INTO reservation_lines (reservation_id, node_id, sku, qty)
            VALUES (%s, %s, %s, %s)
            """,
            [(reservation_id, line.node_id, line.sku, line.qty) for line in lines],
        )
    await hold(conn, lines)
    return reservation_id, expires_at


async def reservation_lines(
    conn: AsyncConnection, reservation_ids: Sequence[UUID]
) -> list[StockLine]:
    """Total held units per node and SKU for these reservations, in lock order."""
    cur = await conn.execute(
        """
        SELECT node_id, sku, SUM(qty)::int AS qty
        FROM reservation_lines
        WHERE reservation_id = ANY(%s)
        GROUP BY node_id, sku
        ORDER BY node_id, sku
        """,
        (list(reservation_ids),),
    )
    return [StockLine(row["node_id"], row["sku"], row["qty"]) for row in await cur.fetchall()]


async def release_reservation(
    conn: AsyncConnection, reservation_id: UUID, from_status: str
) -> bool:
    """Releases a reservation if it's still in from_status; False if it already moved on."""
    cur = await conn.execute(
        "UPDATE reservations SET status = 'RELEASED' WHERE id = %s AND status = %s RETURNING id",
        (reservation_id, from_status),
    )
    if await cur.fetchone() is None:
        return False
    await unhold(conn, await reservation_lines(conn, [reservation_id]))
    return True


async def consume_reservation(conn: AsyncConnection, reservation_id: UUID) -> None:
    """Marks a reservation as used up and its held units as sold."""
    cur = await conn.execute(
        """
        UPDATE reservations SET status = 'CONSUMED'
        WHERE id = %s AND status = 'CHECKING_OUT'
        RETURNING id
        """,
        (reservation_id,),
    )
    if await cur.fetchone() is None:
        raise RuntimeError(f"reservation {reservation_id} is not CHECKING_OUT")
    await sell(conn, await reservation_lines(conn, [reservation_id]))


async def release_expired(pool: AsyncConnectionPool, batch_size: int = 200) -> int:
    """Releases a batch of expired holds; each replica skips rows the other has locked."""
    async with transaction(pool) as conn:
        cur = await conn.execute(
            """
            SELECT id FROM reservations
            WHERE status = 'HELD' AND expires_at < now()
            ORDER BY expires_at
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
            (batch_size,),
        )
        expired = [row["id"] for row in await cur.fetchall()]
        if not expired:
            return 0
        await conn.execute(
            "UPDATE reservations SET status = 'RELEASED' WHERE id = ANY(%s)", (expired,)
        )
        await unhold(conn, await reservation_lines(conn, expired))
    return len(expired)
