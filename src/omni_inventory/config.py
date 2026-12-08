"""Settings for a replica, read once from environment variables."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    """Everything a replica needs to know: where things live and how long to wait."""

    database_url: str
    payment_url: str
    replica_id: str
    hold_seconds: int = 300
    lease_seconds: int = 10
    payment_timeout_seconds: float = 2.0
    unknown_grace_seconds: int = 10
    unknown_deadline_seconds: int = 90
    worker_interval_seconds: float = 1.0
    pool_max_size: int = 20
    crash_at: str | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        """Reads settings from the environment, falling back to local development defaults."""
        env = os.environ
        return cls(
            database_url=env.get(
                "DATABASE_URL", "postgresql://inventory:inventory@127.0.0.1:5432/inventory"
            ),
            payment_url=env.get("PAYMENT_URL", "http://127.0.0.1:9000"),
            replica_id=env.get("REPLICA_ID", "local"),
            hold_seconds=int(env.get("HOLD_SECONDS", 300)),
            lease_seconds=int(env.get("LEASE_SECONDS", 10)),
            payment_timeout_seconds=float(env.get("PAYMENT_TIMEOUT_SECONDS", 2.0)),
            unknown_grace_seconds=int(env.get("UNKNOWN_GRACE_SECONDS", 10)),
            unknown_deadline_seconds=int(env.get("UNKNOWN_DEADLINE_SECONDS", 90)),
            worker_interval_seconds=float(env.get("WORKER_INTERVAL_SECONDS", 1.0)),
            pool_max_size=int(env.get("POOL_MAX_SIZE", 20)),
            crash_at=env.get("CRASH_AT") or None,
        )
