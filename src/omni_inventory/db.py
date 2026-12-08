"""PostgreSQL connection pool and the single transaction helper every write goes through."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool


async def open_pool(database_url: str, max_size: int = 20) -> AsyncConnectionPool:
    """Open a pool whose connections return rows as dicts."""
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
    """Run the block in one transaction on a pooled connection; roll back on any exception."""
    async with pool.connection() as conn, conn.transaction():
        yield conn


def canonical_json(value: Any) -> str:
    """Serialise with sorted keys and no whitespace, so equal values give identical bytes."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
