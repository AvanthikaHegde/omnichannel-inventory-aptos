"""Talks to the payment provider.

The order id doubles as the provider's idempotency key, so charging the same
order again (say, after a crash) never charges the card twice. A timeout or
connection error comes back as UNKNOWN rather than a failure, because the
provider may well have charged the card.
"""

from enum import StrEnum
from typing import Protocol

import httpx


class ChargeStatus(StrEnum):
    APPROVED = "APPROVED"
    DECLINED = "DECLINED"
    VOIDED = "VOIDED"
    NOT_FOUND = "NOT_FOUND"
    UNKNOWN = "UNKNOWN"


class PaymentGateway(Protocol):
    """What the checkout saga needs from a payment provider."""

    async def charge(self, key: str, amount_minor: int) -> ChargeStatus: ...

    async def lookup(self, key: str) -> ChargeStatus: ...

    async def void(self, key: str) -> ChargeStatus: ...

    async def aclose(self) -> None: ...


PROVIDER_STATUSES = {
    "approved": ChargeStatus.APPROVED,
    "declined": ChargeStatus.DECLINED,
    "voided": ChargeStatus.VOIDED,
    "refunded": ChargeStatus.VOIDED,
}


class HttpPaymentGateway:
    """Payment provider over HTTP, with a hard client-side timeout."""

    def __init__(self, base_url: str, timeout_seconds: float) -> None:
        self.client = httpx.AsyncClient(base_url=base_url, timeout=timeout_seconds)

    async def charge(self, key: str, amount_minor: int) -> ChargeStatus:
        return await self._call(
            "POST", "/charges", json={"idempotency_key": key, "amount_minor": amount_minor}
        )

    async def lookup(self, key: str) -> ChargeStatus:
        return await self._call("GET", f"/charges/{key}")

    async def void(self, key: str) -> ChargeStatus:
        return await self._call("POST", f"/charges/{key}/void")

    async def aclose(self) -> None:
        await self.client.aclose()

    async def _call(self, method: str, path: str, **kwargs) -> ChargeStatus:
        """Turns a provider reply into a status; anything unclear becomes UNKNOWN."""
        try:
            response = await self.client.request(method, path, **kwargs)
        except httpx.HTTPError:
            return ChargeStatus.UNKNOWN
        if response.status_code == 404:
            return ChargeStatus.NOT_FOUND
        if response.status_code >= 500:
            return ChargeStatus.UNKNOWN
        try:
            return PROVIDER_STATUSES[response.json()["status"]]
        except (ValueError, KeyError):
            return ChargeStatus.UNKNOWN
