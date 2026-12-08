"""Postgres connection pool, plus the transaction helper every query goes through."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool


async def open_pool(database_url: str, max_size: int = 20) -> AsyncConnectionPool:
    """Opens a connection pool that returns rows as dicts."""
    pool = AsyncConnectionPool(
        database_url,
        min_size=2,
        max_size=max_size,
        kwargs={"row_factory": dict_row},
        open=False,
    )
    await pool.open(wait=True)
    return pool


@asynccontextmanager
async def transaction(pool: AsyncConnectionPool) -> AsyncIterator[AsyncConnection]:
    """Runs the block in one transaction; anything that raises rolls the whole thing back."""
    async with pool.connection() as conn, conn.transaction():
        yield conn


def canonical_json(value: Any) -> str:
    """JSON with sorted keys and no spaces, so the same data always gives the same bytes."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
