"""Mock payment server for simulating the card provider in tests and load runs.

Out of the box about 15% of charges are declined and 5% time out. When a
charge times out, the card really was charged half of the time and the request
was simply lost the other half, which is exactly the ambiguity the engine has
to cope with. Lookups and voids let the engine find out what really happened.
Voiding a key that was never charged blocks it, so a late charge with that key
gets refused.

POST /control lets a test or demo change the rates or force one outcome.
Everything lives in memory and resets when the container restarts.
"""

import asyncio
import os
import random

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI(title="mock payment provider")

charges: dict[str, dict] = {}
config = {
    "decline_rate": float(os.environ.get("DECLINE_RATE", 0.15)),
    "timeout_rate": float(os.environ.get("TIMEOUT_RATE", 0.05)),
    "timeout_delay_seconds": float(os.environ.get("TIMEOUT_DELAY_SECONDS", 5.0)),
    "force": None,
}
OUTCOMES = {"approve", "decline", "timeout_charged", "timeout_lost"}


class ChargeRequest(BaseModel):
    idempotency_key: str
    amount_minor: int


class Control(BaseModel):
    decline_rate: float | None = None
    timeout_rate: float | None = None
    timeout_delay_seconds: float | None = None
    force: str | None = None


@app.post("/charges")
async def charge(request: ChargeRequest):
    """Charges a key once; asking again with the same key returns the first result."""
    existing = charges.get(request.idempotency_key)
    if existing is not None:
        return _reply(existing)
    outcome = config["force"] or _random_outcome()
    if outcome == "decline":
        return _reply(_record(request, "declined"))
    if outcome == "approve":
        return _reply(_record(request, "approved"))
    if outcome == "timeout_charged":
        _record(request, "approved")
    await asyncio.sleep(config["timeout_delay_seconds"])
    raise HTTPException(status_code=504, detail="gateway timeout")


@app.get("/charges/{key}")
async def lookup(key: str):
    if key not in charges:
        raise HTTPException(status_code=404, detail="no such charge")
    return charges[key]


@app.post("/charges/{key}/void")
async def void(key: str):
    """Refunds an approved charge, or blocks a key that never got charged."""
    entry = charges.get(key)
    if entry is None:
        entry = charges[key] = {"idempotency_key": key, "amount_minor": 0, "status": "voided"}
    elif entry["status"] == "approved":
        entry["status"] = "refunded"
    return entry


@app.post("/control")
async def control(update: Control):
    if update.force is not None and update.force not in OUTCOMES | {""}:
        raise HTTPException(status_code=422, detail=f"force must be one of {sorted(OUTCOMES)}")
    changes = update.model_dump(exclude_none=True)
    if "force" in changes:
        changes["force"] = changes["force"] or None
    config.update(changes)
    return config


@app.get("/stats")
async def stats():
    """Quick count of charges by status, handy when checking a harness run."""
    counts: dict[str, int] = {}
    for entry in charges.values():
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    return {"charges": len(charges), "by_status": counts}


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


def _random_outcome() -> str:
    roll = random.random()
    if roll < config["decline_rate"]:
        return "decline"
    if roll < config["decline_rate"] + config["timeout_rate"]:
        return random.choice(["timeout_charged", "timeout_lost"])
    return "approve"


def _record(request: ChargeRequest, status: str) -> dict:
    entry = {
        "idempotency_key": request.idempotency_key,
        "amount_minor": request.amount_minor,
        "status": status,
    }
    charges[request.idempotency_key] = entry
    return entry


def _reply(entry: dict) -> JSONResponse:
    code = 402 if entry["status"] in ("declined", "voided") else 200
    return JSONResponse(entry, status_code=code)
