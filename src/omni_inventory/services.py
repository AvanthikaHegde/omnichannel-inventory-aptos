"""Everything a replica shares between its API handlers and background workers."""

from collections.abc import Callable
from dataclasses import dataclass

from psycopg_pool import AsyncConnectionPool

from omni_inventory.checkout import CheckoutSaga
from omni_inventory.config import Settings
from omni_inventory.db import open_pool
from omni_inventory.idempotency import IdempotencyStore
from omni_inventory.payment import HttpPaymentGateway, PaymentGateway


@dataclass
class Services:
    settings: Settings
    pool: AsyncConnectionPool
    payments: PaymentGateway
    saga: CheckoutSaga
    idempotency: IdempotencyStore

    async def close(self) -> None:
        await self.payments.aclose()
        await self.pool.close()


async def build_services(
    settings: Settings,
    payments: PaymentGateway | None = None,
    crash_hook: Callable[[str], None] | None = None,
) -> Services:
    pool = await open_pool(settings.database_url, settings.pool_max_size)
    payments = payments or HttpPaymentGateway(
        settings.payment_url, settings.payment_timeout_seconds
    )
    return Services(
        settings=settings,
        pool=pool,
        payments=payments,
        saga=CheckoutSaga(pool, payments, settings, crash_hook),
        idempotency=IdempotencyStore(pool, settings.replica_id),
    )
