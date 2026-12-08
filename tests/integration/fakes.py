"""Fake payment provider for tests, where each test decides what the next charge does."""

import asyncio

from omni_inventory.payment import ChargeStatus


class SimulatedCrash(BaseException):
    """Stands in for kill -9: it skips every except Exception, so nothing gets cleaned up."""


class FakeProvider:
    """Shared by both replicas in a test, just like a real provider would be."""

    def __init__(self) -> None:
        self.outcome = "approve"
        self.delay_seconds = 0.0
        self.charges: dict[str, str] = {}
        self.charge_calls: dict[str, int] = {}

    async def charge(self, key: str, amount_minor: int) -> ChargeStatus:
        self.charge_calls[key] = self.charge_calls.get(key, 0) + 1
        if key in self.charges:
            return _status(self.charges[key])
        await asyncio.sleep(self.delay_seconds)
        if self.outcome == "approve":
            self.charges[key] = "approved"
        elif self.outcome == "decline":
            self.charges[key] = "declined"
        elif self.outcome == "timeout_charged":
            self.charges[key] = "approved"
            return ChargeStatus.UNKNOWN
        else:
            return ChargeStatus.UNKNOWN
        return _status(self.charges[key])

    async def lookup(self, key: str) -> ChargeStatus:
        if key not in self.charges:
            return ChargeStatus.NOT_FOUND
        return _status(self.charges[key])

    async def void(self, key: str) -> ChargeStatus:
        self.charges[key] = "refunded" if self.charges.get(key) == "approved" else "voided"
        return ChargeStatus.VOIDED

    async def aclose(self) -> None:
        return None


def _status(provider_status: str) -> ChargeStatus:
    return {
        "approved": ChargeStatus.APPROVED,
        "declined": ChargeStatus.DECLINED,
    }.get(provider_status, ChargeStatus.VOIDED)
