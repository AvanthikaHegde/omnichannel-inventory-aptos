"""Load script: fires thousands of concurrent checkouts at the API, like a flash sale.

Every checkout gets a random cart of 1-3 lines from the seeded SKUs and a
random delivery address in the city. Like a real client, it retries with the
same Idempotency-Key when the request never got a proper answer (connection
dropped, 502/503/504 from nginx, or the first call still running), which is
exactly what happens to clients when a replica is killed mid-run.

Every request and its final response go to harness/out/requests.jsonl, which
the replay check uses afterwards.

    python -m harness.load --checkouts 5000 --concurrency 200
"""

import argparse
import asyncio
import json
import os
import random
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

OUT_DIR = Path(__file__).parent / "out"
CITY_CENTRE = (12.9716, 77.5946)
RETRY_STATUSES = {502, 503, 504}
MAX_ATTEMPTS = 6


@dataclass
class Result:
    key: str
    body: dict
    status: int
    response: str
    attempts: int
    seconds: float


def make_carts(count: int, skus: list[str], seed: int, run_id: str) -> list[tuple[str, dict]]:
    """Idempotency key and request body for every checkout in the run, fixed by the seed."""
    rng = random.Random(seed)
    carts = []
    for i in range(count):
        lines = [
            {"sku": sku, "qty": rng.randint(1, 2)}
            for sku in sorted(rng.sample(skus, rng.randint(1, 3)))
        ]
        ship_to = {
            "lat": round(CITY_CENTRE[0] + rng.uniform(-0.15, 0.15), 5),
            "lon": round(CITY_CENTRE[1] + rng.uniform(-0.15, 0.15), 5),
        }
        carts.append((f"{run_id}-{i:05d}", {"lines": lines, "ship_to": ship_to}))
    return carts


def should_retry(status: int | None, response_text: str) -> bool:
    """Retry when there was no real answer yet; a 409 OUT_OF_STOCK is a real answer."""
    if status is None or status in RETRY_STATUSES:
        return True
    return status == 409 and "REQUEST_IN_PROGRESS" in response_text


async def checkout(client: httpx.AsyncClient, key: str, body: dict, backoff: float = 0.2) -> Result:
    """One checkout, retried with the same key until it gets a real answer or gives up."""
    started = time.perf_counter()
    status, text, attempt = None, "", 0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = await client.post("/checkout", json=body, headers={"Idempotency-Key": key})
            status, text = response.status_code, response.text
        except httpx.HTTPError as error:
            status, text = None, f"{type(error).__name__}: {error}"
        if not should_retry(status, text):
            break
        await asyncio.sleep(backoff * attempt)
    return Result(key, body, status or 0, text, attempt, time.perf_counter() - started)


async def run(base_url: str, carts: list[tuple[str, dict]], concurrency: int) -> list[Result]:
    """Sends every checkout with at most `concurrency` in flight at once."""
    gate = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(base_url=base_url, timeout=30, limits=limits) as client:

        async def one(key: str, body: dict) -> Result:
            async with gate:
                return await checkout(client, key, body)

        return await asyncio.gather(*(one(key, body) for key, body in carts))


def run_in_processes(
    base_url: str, carts: list[tuple[str, dict]], concurrency: int, processes: int
) -> list[Result]:
    """Splits the carts across client processes, since one Python process can't keep up.

    A single process tops out at roughly 100 requests in flight before the client,
    not the server, becomes the bottleneck. Each process gets an equal share of
    the carts and of the concurrency.
    """
    if processes <= 1:
        return asyncio.run(run(base_url, carts, concurrency))
    shares = [carts[i::processes] for i in range(processes)]
    per_process = max(1, concurrency // processes)
    with ProcessPoolExecutor(max_workers=processes) as pool:
        batches = pool.map(_run_share, [(base_url, share, per_process) for share in shares])
        return [result for batch in batches for result in batch]


def _run_share(job: tuple[str, list[tuple[str, dict]], int]) -> list[Result]:
    base_url, carts, concurrency = job
    return asyncio.run(run(base_url, carts, concurrency))


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty list."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, round(pct / 100 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def report(results: list[Result], wall_seconds: float) -> dict:
    latencies = [result.seconds for result in results]
    return {
        "checkouts": len(results),
        "wall_seconds": round(wall_seconds, 2),
        "per_second": round(len(results) / wall_seconds, 1) if wall_seconds else 0,
        "status_codes": dict(sorted(Counter(result.status for result in results).items())),
        "retried": sum(result.attempts > 1 for result in results),
        "latency_ms": {
            name: round(percentile(latencies, pct) * 1000, 1)
            for name, pct in (("p50", 50), ("p95", 95), ("p99", 99))
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--checkouts", type=int, default=5000)
    parser.add_argument("--concurrency", type=int, default=200)
    parser.add_argument("--processes", type=int, default=min(8, os.cpu_count() or 1))
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--run-id", default=f"run{int(time.time())}")
    args = parser.parse_args()

    snapshot = json.loads((OUT_DIR / "initial_stock.json").read_text())
    skus = sorted({row["sku"] for row in snapshot["stock"]})
    carts = make_carts(args.checkouts, skus, args.seed, args.run_id)

    started = time.perf_counter()
    results = run_in_processes(args.base_url, carts, args.concurrency, args.processes)
    summary = report(results, time.perf_counter() - started)

    OUT_DIR.mkdir(exist_ok=True)
    with (OUT_DIR / "requests.jsonl").open("w") as out:
        for result in results:
            out.write(json.dumps(asdict(result)) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
