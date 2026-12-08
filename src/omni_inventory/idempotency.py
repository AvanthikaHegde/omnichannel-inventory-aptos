"""Idempotency-Key handling: each key runs once, and every retry gets the saved response.

Claiming a key is a single INSERT ... ON CONFLICT, so two replicas can never
both own it. A retry that arrives while the first call is still running polls
until the response is saved. If the owner dies before it creates an order, its
claim times out and a waiting retry takes over and runs the request. Once an
order exists, whichever replica finishes the saga saves the response.
"""

import asyncio
import hashlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from psycopg_pool import AsyncConnectionPool

from omni_inventory.db import canonical_json, transaction


@dataclass(frozen=True)
class StoredResponse:
    code: int
    body: str


class KeyReusedWithDifferentRequest(Exception):
    """The key was already used for a different request."""


class StillInProgress(Exception):
    """The first call with this key didn't finish within the wait limit."""


class IdempotencyStore:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        owner: str,
        claim_seconds: float = 30.0,
        wait_seconds: float = 30.0,
        poll_seconds: float = 0.05,
    ) -> None:
        self.pool = pool
        self.owner = owner
        self.claim_seconds = claim_seconds
        self.wait_seconds = wait_seconds
        self.poll_seconds = poll_seconds

    async def run(
        self,
        key: str,
        scope: str,
        payload: dict,
        handler: Callable[[], Awaitable[StoredResponse]],
    ) -> StoredResponse:
        """Runs the handler once for this key, or waits for the first call and returns that."""
        request_hash = hashlib.sha256(canonical_json([scope, payload]).encode()).hexdigest()
        deadline = time.monotonic() + self.wait_seconds
        while True:
            if await self._claim(key, scope, request_hash):
                return await self._execute(key, handler)
            row = await self._fetch(key)
            if row is not None:
                if row["request_hash"] != request_hash:
                    raise KeyReusedWithDifferentRequest(key)
                if row["status"] == "DONE":
                    return StoredResponse(row["response_code"], row["response_body"])
            if time.monotonic() > deadline:
                raise StillInProgress(key)
            await asyncio.sleep(self.poll_seconds)

    async def _claim(self, key: str, scope: str, request_hash: str) -> bool:
        """Inserts the key, or takes over a claim whose owner died before creating an order."""
        async with transaction(self.pool) as conn:
            cur = await conn.execute(
                """
                INSERT INTO idempotency_keys
                    (key, scope, request_hash, status, owner, locked_until)
                VALUES (%(key)s, %(scope)s, %(hash)s, 'IN_PROGRESS', %(owner)s,
                        now() + make_interval(secs => %(claim)s))
                ON CONFLICT (key) DO UPDATE
                    SET owner = EXCLUDED.owner, locked_until = EXCLUDED.locked_until
                    WHERE idempotency_keys.status = 'IN_PROGRESS'
                      AND idempotency_keys.order_id IS NULL
                      AND idempotency_keys.locked_until < now()
                      AND idempotency_keys.request_hash = EXCLUDED.request_hash
                RETURNING key
                """,
                {
                    "key": key,
                    "scope": scope,
                    "hash": request_hash,
                    "owner": self.owner,
                    "claim": self.claim_seconds,
                },
            )
            return await cur.fetchone() is not None

    async def _execute(
        self, key: str, handler: Callable[[], Awaitable[StoredResponse]]
    ) -> StoredResponse:
        """Runs the handler and saves its answer; on error frees the key unless an order exists."""
        try:
            response = await handler()
        except Exception:
            async with transaction(self.pool) as conn:
                await conn.execute(
                    """
                    DELETE FROM idempotency_keys
                    WHERE key = %s AND status = 'IN_PROGRESS' AND order_id IS NULL
                    """,
                    (key,),
                )
            raise
        async with transaction(self.pool) as conn:
            await conn.execute(
                """
                UPDATE idempotency_keys
                SET status = 'DONE', response_code = %s, response_body = %s
                WHERE key = %s AND status = 'IN_PROGRESS'
                """,
                (response.code, response.body, key),
            )
        stored = await self._fetch(key)
        return StoredResponse(stored["response_code"], stored["response_body"])

    async def _fetch(self, key: str) -> dict | None:
        async with transaction(self.pool) as conn:
            cur = await conn.execute(
                """
                SELECT request_hash, status, response_code, response_body
                FROM idempotency_keys WHERE key = %s
                """,
                (key,),
            )
            return await cur.fetchone()
