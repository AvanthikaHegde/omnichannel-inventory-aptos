"""HTTP endpoints. Every write needs an Idempotency-Key header."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, model_validator

from omni_inventory.checkout import ReservationNotHeld
from omni_inventory.db import canonical_json, transaction
from omni_inventory.idempotency import (
    KeyReusedWithDifferentRequest,
    StillInProgress,
    StoredResponse,
)
from omni_inventory.inventory.reserve import OutOfStock, Reservation, reserve
from omni_inventory.services import Services

router = APIRouter()
IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key")]


class Line(BaseModel):
    sku: str
    qty: int = Field(gt=0)


class ShipTo(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class ReservationRequest(BaseModel):
    cart_id: str
    lines: list[Line] = Field(min_length=1)
    ship_to: ShipTo


class CheckoutRequest(BaseModel):
    """Either checks out an existing reservation, or reserves and checks out in one call."""

    reservation_id: UUID | None = None
    cart_id: str | None = None
    lines: list[Line] | None = Field(default=None, min_length=1)
    ship_to: ShipTo | None = None

    @model_validator(mode="after")
    def one_source(self) -> "CheckoutRequest":
        has_lines = self.lines is not None and self.ship_to is not None
        if (self.reservation_id is not None) == has_lines:
            raise ValueError("send either reservation_id, or lines with ship_to")
        return self


@router.post("/reservations")
async def create_reservation(
    body: ReservationRequest, request: Request, idempotency_key: IdempotencyKey = None
) -> Response:
    services = _services(request)

    async def handler() -> StoredResponse:
        try:
            reservation = await _reserve(services, body.cart_id, body.lines, body.ship_to)
        except OutOfStock:
            return _error(409, "OUT_OF_STOCK")
        return StoredResponse(201, canonical_json(_reservation_body(reservation)))

    return await _idempotent(services, idempotency_key, "POST /reservations", body, handler)


@router.post("/checkout")
async def checkout(
    body: CheckoutRequest, request: Request, idempotency_key: IdempotencyKey = None
) -> Response:
    services = _services(request)

    async def handler() -> StoredResponse:
        reservation_id = body.reservation_id
        if reservation_id is None:
            try:
                reservation = await _reserve(
                    services, body.cart_id or idempotency_key, body.lines, body.ship_to
                )
            except OutOfStock:
                return _error(409, "OUT_OF_STOCK")
            reservation_id = reservation.id
        try:
            lease = await services.saga.begin(reservation_id, idempotency_key)
        except ReservationNotHeld:
            return _error(409, "RESERVATION_NOT_HELD")
        await services.saga.run(lease)
        code, payload = await services.saga.response(lease.order_id)
        return StoredResponse(code, payload)

    return await _idempotent(services, idempotency_key, "POST /checkout", body, handler)


@router.get("/orders/{order_id}")
async def get_order(order_id: UUID, request: Request) -> Response:
    found = await _services(request).saga.response(order_id)
    if found is None:
        return _json(404, {"error": "NOT_FOUND"})
    return Response(found[1], status_code=200, media_type="application/json")


@router.get("/orders/{order_id}/allocation/explain")
async def explain_allocation(order_id: UUID, request: Request) -> Response:
    """Shows why each node was picked or skipped when the stock was held."""
    async with transaction(_services(request).pool) as conn:
        cur = await conn.execute(
            """
            SELECT o.id, o.status, r.plan
            FROM orders o JOIN reservations r ON r.id = o.reservation_id
            WHERE o.id = %s
            """,
            (order_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return _json(404, {"error": "NOT_FOUND"})
    return _json(200, {"order_id": str(row["id"]), "status": row["status"]} | row["plan"])


@router.get("/reservations/{reservation_id}")
async def get_reservation(reservation_id: UUID, request: Request) -> Response:
    async with transaction(_services(request).pool) as conn:
        cur = await conn.execute(
            "SELECT id, status, expires_at FROM reservations WHERE id = %s", (reservation_id,)
        )
        row = await cur.fetchone()
        if row is None:
            return _json(404, {"error": "NOT_FOUND"})
        cur = await conn.execute(
            """
            SELECT node_id, sku, qty FROM reservation_lines
            WHERE reservation_id = %s ORDER BY node_id, sku
            """,
            (reservation_id,),
        )
        lines = await cur.fetchall()
    return _json(
        200,
        {
            "reservation_id": str(row["id"]),
            "status": row["status"],
            "expires_at": row["expires_at"].isoformat(),
            "lines": lines,
        },
    )


@router.get("/stock/{sku}")
async def get_stock(sku: str, request: Request) -> Response:
    """Per-node numbers for one SKU, mostly useful for demos and debugging."""
    async with transaction(_services(request).pool) as conn:
        cur = await conn.execute(
            """
            SELECT node_id, on_hand, reserved, sold, safety_stock,
                   on_hand - reserved - sold AS available
            FROM stock WHERE sku = %s ORDER BY node_id
            """,
            (sku,),
        )
        rows = await cur.fetchall()
    return _json(200, {"sku": sku, "nodes": rows})


@router.get("/healthz")
async def healthz(request: Request) -> Response:
    services = _services(request)
    async with transaction(services.pool) as conn:
        await conn.execute("SELECT 1")
    return _json(200, {"status": "ok", "replica": services.settings.replica_id})


async def _idempotent(
    services: Services, key: str | None, scope: str, body: BaseModel, handler
) -> Response:
    if not key:
        return _json(400, {"error": "IDEMPOTENCY_KEY_REQUIRED"})
    try:
        stored = await services.idempotency.run(key, scope, body.model_dump(mode="json"), handler)
    except KeyReusedWithDifferentRequest:
        return _json(422, {"error": "IDEMPOTENCY_KEY_REUSED"})
    except StillInProgress:
        return _json(409, {"error": "REQUEST_IN_PROGRESS"})
    return Response(stored.body, status_code=stored.code, media_type="application/json")


async def _reserve(
    services: Services, cart_id: str, lines: list[Line], ship_to: ShipTo
) -> Reservation:
    demand: dict[str, int] = {}
    for line in lines:
        demand[line.sku] = demand.get(line.sku, 0) + line.qty
    return await reserve(
        services.pool, cart_id, demand, (ship_to.lat, ship_to.lon), services.settings.hold_seconds
    )


def _reservation_body(reservation: Reservation) -> dict:
    return {
        "reservation_id": str(reservation.id),
        "status": "HELD",
        "expires_at": reservation.expires_at.isoformat(),
        "lines": [
            {"node_id": line.node_id, "sku": line.sku, "qty": line.qty}
            for line in reservation.lines
        ],
        "shipment_count": reservation.plan["shipment_count"],
    }


def _services(request: Request) -> Services:
    return request.app.state.services


def _error(code: int, error: str) -> StoredResponse:
    return StoredResponse(code, canonical_json({"error": error}))


def _json(code: int, payload: dict) -> Response:
    return JSONResponse(payload, status_code=code)
