"""Starts one replica: the HTTP API plus its background workers."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from omni_inventory.api import router
from omni_inventory.config import Settings
from omni_inventory.services import Services, build_services
from omni_inventory.workers import start_workers


def create_app(services: Services | None = None) -> FastAPI:
    """Builds the app around given services in tests, or sets up its own on startup."""
    if services is not None:
        app = FastAPI(title="omnichannel inventory")
        app.state.services = services
    else:
        app = FastAPI(title="omnichannel inventory", lifespan=_lifespan)
    app.include_router(router)
    return app


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    services = await build_services(Settings.from_env())
    app.state.services = services
    workers = start_workers(services)
    try:
        yield
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        await services.close()


app = create_app()
