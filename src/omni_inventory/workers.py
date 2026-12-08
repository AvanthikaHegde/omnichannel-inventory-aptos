"""Background jobs every replica runs: expiry sweeper, saga recovery, payment reconciler.

Each job claims its rows with FOR UPDATE SKIP LOCKED, so both replicas can run
all three side by side without handling the same row twice. A job that found
work goes again straight away; an idle one waits a moment before looking again.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from omni_inventory.inventory.stock import release_expired
from omni_inventory.services import Services

log = logging.getLogger(__name__)


async def sweep_once(services: Services) -> int:
    """Releases expired holds, so stock comes back without anyone calling the API."""
    return await release_expired(services.pool)


async def recover_once(services: Services) -> int:
    """Resumes orders whose replica died or stalled halfway through checkout."""
    leases = await services.saga.claim_stalled()
    await _all(services.saga.run(lease) for lease in leases)
    return len(leases)


async def reconcile_once(services: Services) -> int:
    """Checks on orders whose payment result is unknown and settles them."""
    claims = await services.saga.claim_unknown()
    await _all(services.saga.reconcile(claim) for claim in claims)
    return len(claims)


WORKERS: dict[str, Callable[[Services], Awaitable[int]]] = {
    "sweeper": sweep_once,
    "recovery": recover_once,
    "reconciler": reconcile_once,
}


def start_workers(services: Services) -> list[asyncio.Task]:
    return [
        asyncio.create_task(_loop(name, step, services), name=name)
        for name, step in WORKERS.items()
    ]


async def _loop(name: str, step: Callable[[Services], Awaitable[int]], services: Services) -> None:
    while True:
        try:
            handled = await step(services)
        except Exception:
            log.exception("%s step failed", name)
            handled = 0
        if not handled:
            await asyncio.sleep(services.settings.worker_interval_seconds)


async def _all(coroutines) -> None:
    for result in await asyncio.gather(*coroutines, return_exceptions=True):
        if isinstance(result, Exception):
            log.error("saga step failed", exc_info=result)
