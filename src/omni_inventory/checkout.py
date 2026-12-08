"""Checkout saga: confirm the reservation, charge the card, allocate, confirm the order.

    HELD reservation  ->  CHECKING_OUT + order PAYMENT_PENDING      (one transaction)
    charge the card, using the order id as the provider's idempotency key
        approved  ->  PAID  ->  held units sold + CONFIRMED          (one transaction)
        declined  ->  held units released + PAYMENT_DECLINED         (one transaction)
        timeout   ->  PAYMENT_UNKNOWN, units stay held, reconciler takes over

The nodes were already picked and held when the cart was reserved, so the
allocation step just turns those holds into sales and can never run short.

Every step is saved before the next side effect, so any replica can pick an
order up where it was left. The replica working on an order holds a short
lease on it, and every update checks the order's version and lease owner, so a
replica that stalled and lost its lease can't overwrite newer progress.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from omni_inventory.config import Settings
from omni_inventory.db import canonical_json, transaction
from omni_inventory.inventory.stock import consume_reservation, release_reservation
from omni_inventory.payment import ChargeStatus, PaymentGateway

FINAL_CODES = {"CONFIRMED": 201, "PAYMENT_DECLINED": 402, "FAILED": 402}
MAX_RECHECK_DELAY_SECONDS = 10


class ReservationNotHeld(Exception):
    """The reservation doesn't exist, has expired, or is already being checked out."""


@dataclass(frozen=True)
class Lease:
    order_id: UUID
    version: int


@dataclass(frozen=True)
class UnknownClaim:
    lease: Lease
    unknown_for_seconds: float
    attempts: int


def exit_on(crash_at: str | None) -> Callable[[str], None]:
    """Crash switch for demos: kills the process on the spot at the named step, like kill -9."""

    def hook(point: str) -> None:
        if point == crash_at:
            os._exit(137)

    return hook


class CheckoutSaga:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        payments: PaymentGateway,
        settings: Settings,
        crash_hook: Callable[[str], None] | None = None,
    ) -> None:
        self.pool = pool
        self.payments = payments
        self.settings = settings
        self.owner = settings.replica_id
        self.crash_hook = crash_hook or exit_on(settings.crash_at)

    async def begin(self, reservation_id: UUID, idempotency_key: str | None = None) -> Lease:
        """Moves the reservation out of the sweeper's reach and saves an order leased to us."""
        order_id = uuid4()
        async with transaction(self.pool) as conn:
            cur = await conn.execute(
                """
                UPDATE reservations SET status = 'CHECKING_OUT'
                WHERE id = %s AND status = 'HELD' AND expires_at > now()
                RETURNING id
                """,
                (reservation_id,),
            )
            if await cur.fetchone() is None:
                raise ReservationNotHeld(reservation_id)
            await conn.execute(
                """
                INSERT INTO orders
                    (id, reservation_id, status, amount_minor, version, lease_owner, lease_until)
                SELECT %(order)s, %(reservation)s, 'PAYMENT_PENDING',
                       COALESCE(SUM(l.qty * k.price_minor), 0), 1, %(owner)s,
                       now() + make_interval(secs => %(lease)s)
                FROM reservation_lines l
                JOIN skus k ON k.sku = l.sku
                WHERE l.reservation_id = %(reservation)s
                """,
                {
                    "order": order_id,
                    "reservation": reservation_id,
                    "owner": self.owner,
                    "lease": self.settings.lease_seconds,
                },
            )
            if idempotency_key is not None:
                await conn.execute(
                    "UPDATE idempotency_keys SET order_id = %s WHERE key = %s",
                    (order_id, idempotency_key),
                )
        return Lease(order_id, 1)

    async def run(self, lease: Lease | None) -> None:
        """Moves the order on from its saved step for as long as this replica still owns it."""
        while lease is not None:
            order = await self._load(lease.order_id)
            if order["version"] != lease.version or order["lease_owner"] != self.owner:
                return
            if order["status"] == "PAYMENT_PENDING":
                lease = await self._charge(order, lease)
            elif order["status"] == "PAID":
                lease = await self._confirm(lease)
            else:
                return

    async def reconcile(self, claim: UnknownClaim) -> None:
        """Asks the provider what really happened to a timed-out charge, then settles the order."""
        lease = claim.lease
        key = str(lease.order_id)
        status = await self.payments.lookup(key)
        if status is ChargeStatus.APPROVED:
            await self.run(await self._advance(lease, "PAID"))
            return
        if status is ChargeStatus.DECLINED:
            await self._fail(lease, "PAYMENT_DECLINED", "payment_declined")
            return
        if status is ChargeStatus.VOIDED:
            await self._fail(lease, "FAILED", "payment_voided")
            return

        not_charged = (
            status is ChargeStatus.NOT_FOUND
            and claim.unknown_for_seconds >= self.settings.unknown_grace_seconds
        )
        past_deadline = claim.unknown_for_seconds >= self.settings.unknown_deadline_seconds
        if not_charged or past_deadline:
            voided = await self.payments.void(key)
            if voided is ChargeStatus.VOIDED:
                await self._fail(lease, "FAILED", "payment_not_charged")
                return
            if past_deadline:
                await self._fail(lease, "FAILED", "payment_unresolved_refund_required")
                return
        delay = min(2**claim.attempts, MAX_RECHECK_DELAY_SECONDS)
        await self._park_unknown(lease, delay)

    async def claim_stalled(self, limit: int = 20) -> list[Lease]:
        """Picks up in-progress orders whose replica died or stopped working on them."""
        async with transaction(self.pool) as conn:
            cur = await conn.execute(
                """
                UPDATE orders o
                SET lease_owner = %(owner)s,
                    lease_until = now() + make_interval(secs => %(lease)s),
                    version = o.version + 1
                FROM (
                    SELECT id FROM orders
                    WHERE status IN ('PAYMENT_PENDING', 'PAID') AND lease_until < now()
                    ORDER BY lease_until
                    LIMIT %(limit)s
                    FOR UPDATE SKIP LOCKED
                ) due
                WHERE o.id = due.id
                RETURNING o.id, o.version
                """,
                {"owner": self.owner, "lease": self.settings.lease_seconds, "limit": limit},
            )
            return [Lease(row["id"], row["version"]) for row in await cur.fetchall()]

    async def claim_unknown(self, limit: int = 20) -> list[UnknownClaim]:
        """Picks up PAYMENT_UNKNOWN orders that are due for another check with the provider."""
        async with transaction(self.pool) as conn:
            cur = await conn.execute(
                """
                UPDATE orders o
                SET lease_owner = %(owner)s,
                    lease_until = now() + make_interval(secs => %(lease)s),
                    version = o.version + 1
                FROM (
                    SELECT id FROM orders
                    WHERE status = 'PAYMENT_UNKNOWN' AND next_check_at <= now()
                      AND (lease_until IS NULL OR lease_until < now())
                    ORDER BY next_check_at
                    LIMIT %(limit)s
                    FOR UPDATE SKIP LOCKED
                ) due
                WHERE o.id = due.id
                RETURNING o.id, o.version, o.check_attempts,
                          EXTRACT(EPOCH FROM now() - o.unknown_since)::float8 AS unknown_for
                """,
                {"owner": self.owner, "lease": self.settings.lease_seconds, "limit": limit},
            )
            return [
                UnknownClaim(
                    Lease(row["id"], row["version"]), row["unknown_for"], row["check_attempts"]
                )
                for row in await cur.fetchall()
            ]

    async def response(self, order_id: UUID) -> tuple[int, str] | None:
        """The status code and body that describe this order right now."""
        async with transaction(self.pool) as conn:
            cur = await conn.execute("SELECT * FROM orders WHERE id = %s", (order_id,))
            order = await cur.fetchone()
            if order is None:
                return None
            return await _order_response(conn, order)

    async def _charge(self, order: dict, lease: Lease) -> Lease | None:
        outcome = await self.payments.charge(str(lease.order_id), order["amount_minor"])
        self.crash_hook("after_charge")
        if outcome is ChargeStatus.APPROVED:
            lease = await self._advance(lease, "PAID")
            self.crash_hook("after_payment")
            return lease
        if outcome is ChargeStatus.DECLINED:
            await self._fail(lease, "PAYMENT_DECLINED", "payment_declined")
            return None
        await self._park_unknown(lease, delay_seconds=1)
        return None

    async def _confirm(self, lease: Lease) -> None:
        """Turns the held units into sales and confirms the order, in one transaction."""
        async with transaction(self.pool) as conn:
            order = await self._finish(conn, lease, "CONFIRMED", None)
            if order is None:
                return
            await consume_reservation(conn, order["reservation_id"])
            await _store_response(conn, order)

    async def _fail(self, lease: Lease, status: str, reason: str) -> None:
        """Undoes the checkout: releases the held units and closes the order, in one transaction."""
        async with transaction(self.pool) as conn:
            order = await self._finish(conn, lease, status, reason)
            if order is None:
                return
            await release_reservation(conn, order["reservation_id"], "CHECKING_OUT")
            await _store_response(conn, order)

    async def _advance(self, lease: Lease, status: str) -> Lease | None:
        async with transaction(self.pool) as conn:
            cur = await conn.execute(
                """
                UPDATE orders
                SET status = %s, version = version + 1, updated_at = now(),
                    lease_until = now() + make_interval(secs => %s)
                WHERE id = %s AND version = %s AND lease_owner = %s
                RETURNING version
                """,
                (status, self.settings.lease_seconds, lease.order_id, lease.version, self.owner),
            )
            row = await cur.fetchone()
        return None if row is None else Lease(lease.order_id, row["version"])

    async def _park_unknown(self, lease: Lease, delay_seconds: float) -> None:
        """Hands the order to the reconciler; the units stay held in the meantime."""
        async with transaction(self.pool) as conn:
            await conn.execute(
                """
                UPDATE orders
                SET status = 'PAYMENT_UNKNOWN', version = version + 1, updated_at = now(),
                    unknown_since = COALESCE(unknown_since, now()),
                    next_check_at = now() + make_interval(secs => %s),
                    check_attempts = check_attempts + 1,
                    lease_owner = NULL, lease_until = NULL
                WHERE id = %s AND version = %s AND lease_owner = %s
                """,
                (delay_seconds, lease.order_id, lease.version, self.owner),
            )

    async def _finish(
        self, conn: AsyncConnection, lease: Lease, status: str, reason: str | None
    ) -> dict | None:
        cur = await conn.execute(
            """
            UPDATE orders
            SET status = %s, failure_reason = %s, version = version + 1, updated_at = now(),
                lease_owner = NULL, lease_until = NULL, next_check_at = NULL
            WHERE id = %s AND version = %s AND lease_owner = %s
            RETURNING *
            """,
            (status, reason, lease.order_id, lease.version, self.owner),
        )
        return await cur.fetchone()

    async def _load(self, order_id: UUID) -> dict:
        async with transaction(self.pool) as conn:
            cur = await conn.execute("SELECT * FROM orders WHERE id = %s", (order_id,))
            return await cur.fetchone()


async def _order_response(conn: AsyncConnection, order: dict) -> tuple[int, str]:
    """Status code and JSON body for an order: 201 or 402 once final, 202 while in progress."""
    body = {
        "order_id": str(order["id"]),
        "reservation_id": str(order["reservation_id"]),
        "status": order["status"],
        "amount_minor": order["amount_minor"],
    }
    if order["failure_reason"]:
        body["reason"] = order["failure_reason"]
    if order["status"] == "CONFIRMED":
        cur = await conn.execute(
            """
            SELECT node_id, sku, qty FROM reservation_lines
            WHERE reservation_id = %s ORDER BY node_id, sku
            """,
            (order["reservation_id"],),
        )
        shipments: dict[str, list[dict]] = {}
        for line in await cur.fetchall():
            shipments.setdefault(line["node_id"], []).append(
                {"sku": line["sku"], "qty": line["qty"]}
            )
        body["shipments"] = [{"node_id": node, "lines": lines} for node, lines in shipments.items()]
    return FINAL_CODES.get(order["status"], 202), canonical_json(body)


async def _store_response(conn: AsyncConnection, order: dict) -> None:
    """Saves the final response on the order's idempotency key so retries get the same answer."""
    code, body = await _order_response(conn, order)
    await conn.execute(
        """
        UPDATE idempotency_keys
        SET status = 'DONE', response_code = %s, response_body = %s
        WHERE order_id = %s AND status = 'IN_PROGRESS'
        """,
        (code, body, order["id"]),
    )
