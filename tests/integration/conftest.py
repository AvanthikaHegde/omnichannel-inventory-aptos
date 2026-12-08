"""Test setup against a real Postgres: a fresh schema, seed helpers and two replicas.

Each replica is a full app with its own connection pool, so races between them
are real races inside Postgres, not simulated ones.
"""

import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from omni_inventory.config import Settings
from omni_inventory.main import create_app
from omni_inventory.services import Services, build_services
from tests.integration.fakes import FakeProvider

DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://inventory:inventory@127.0.0.1:5432/inventory_test"
)
SCHEMA = Path(__file__).resolve().parents[2] / "db" / "migrations" / "001_schema.sql"
KM_PER_DEGREE_AT_EQUATOR = 111.19508
SHIP_TO = {"lat": 0.0, "lon": 0.0}
TABLES = "idempotency_keys, orders, reservation_lines, reservations, stock, skus, nodes"


@pytest.fixture(scope="session")
def event_loop_policy():
    if sys.platform == "win32":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest.fixture(scope="session")
def database_url() -> str:
    """Creates the test database if it's missing and loads the schema once per run."""
    admin_url = DATABASE_URL.rsplit("/", 1)[0] + "/postgres"
    name = DATABASE_URL.rsplit("/", 1)[1]
    try:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (name,)
            ).fetchone()
            if not exists:
                conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    except psycopg.OperationalError as error:
        pytest.skip(f"PostgreSQL not reachable: {error}")
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.execute(SCHEMA.read_text())
    return DATABASE_URL


@pytest.fixture
def db(database_url):
    """Plain connection to an emptied database, used to seed data and check results."""
    with psycopg.connect(database_url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute(f"TRUNCATE {TABLES} CASCADE")
        yield Db(conn)


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@dataclass
class Replica:
    services: Services
    client: httpx.AsyncClient


@pytest.fixture
async def replicas(database_url, db, provider):
    """Starts replicas that share one database and one payment provider."""
    started: list[Replica] = []

    async def start(name: str, crash_hook=None, **overrides) -> Replica:
        options = {"unknown_grace_seconds": 0, "pool_max_size": 10} | overrides
        settings = Settings(
            database_url=database_url, payment_url="http://unused", replica_id=name, **options
        )
        services = await build_services(settings, provider, crash_hook)
        transport = httpx.ASGITransport(app=create_app(services))
        replica = Replica(services, httpx.AsyncClient(transport=transport, base_url="http://test"))
        started.append(replica)
        return replica

    yield start
    for replica in started:
        await replica.client.aclose()
        await replica.services.pool.close()


class Db:
    """Helpers to seed data and read counters straight from Postgres."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def node(self, node_id: str, km: float, kind: str = "WAREHOUSE") -> None:
        """Adds a node km kilometres east of the delivery address, along the equator."""
        self.conn.execute(
            "INSERT INTO nodes (id, kind, lat, lon) VALUES (%s, %s, 0, %s)",
            (node_id, kind, km / KM_PER_DEGREE_AT_EQUATOR),
        )

    def stock(self, node_id: str, sku: str, on_hand: int, safety_stock: int = 0) -> None:
        self.conn.execute(
            "INSERT INTO skus (sku, price_minor) VALUES (%s, 1000) ON CONFLICT DO NOTHING", (sku,)
        )
        self.conn.execute(
            "INSERT INTO stock (node_id, sku, on_hand, safety_stock) VALUES (%s, %s, %s, %s)",
            (node_id, sku, on_hand, safety_stock),
        )

    def counters(self, node_id: str, sku: str) -> dict:
        return self.conn.execute(
            """
            SELECT on_hand - reserved - sold AS available, reserved, sold
            FROM stock WHERE node_id = %s AND sku = %s
            """,
            (node_id, sku),
        ).fetchone()

    def scalar(self, query: str, params: tuple = ()):
        row = self.conn.execute(query, params).fetchone()
        return next(iter(row.values()))

    def order(self, order_id) -> dict:
        return self.conn.execute("SELECT * FROM orders WHERE id = %s", (order_id,)).fetchone()

    def assert_stock_invariant(self) -> None:
        """Checks the counters match the reservations behind them and nothing is oversold."""
        broken = self.conn.execute(
            """
            SELECT s.node_id, s.sku, s.reserved, s.sold,
                   COALESCE(SUM(l.qty) FILTER (WHERE r.status IN ('HELD', 'CHECKING_OUT')), 0)
                       AS held_by_reservations,
                   COALESCE(SUM(l.qty) FILTER (WHERE r.status = 'CONSUMED'), 0)
                       AS sold_by_reservations
            FROM stock s
            LEFT JOIN reservation_lines l ON l.node_id = s.node_id AND l.sku = s.sku
            LEFT JOIN reservations r ON r.id = l.reservation_id
            GROUP BY s.node_id, s.sku, s.reserved, s.sold, s.on_hand, s.safety_stock
            HAVING s.reserved <> COALESCE(SUM(l.qty) FILTER (
                       WHERE r.status IN ('HELD', 'CHECKING_OUT')), 0)
                OR s.sold <> COALESCE(SUM(l.qty) FILTER (WHERE r.status = 'CONSUMED'), 0)
                OR s.reserved + s.sold > GREATEST(s.on_hand - s.safety_stock, 0)
            """
        ).fetchall()
        assert broken == []


def checkout_body(*lines: tuple[str, int]) -> dict:
    return {"lines": [{"sku": sku, "qty": qty} for sku, qty in lines], "ship_to": SHIP_TO}


def reservation_body(cart_id: str, *lines: tuple[str, int]) -> dict:
    return {"cart_id": cart_id} | checkout_body(*lines)
