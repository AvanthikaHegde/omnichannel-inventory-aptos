"""Replay check: resend a sample of earlier checkouts with their original keys.

Picks 500 requests at random from the last load run (harness/out/requests.jsonl),
sends each again with the same Idempotency-Key and body, and checks that:

  * every reply has the same status code and exactly the same body as the first time
  * the number of orders in the database hasn't moved

Exits with status 1 and lists the differences if either check fails.

    python -m harness.replay --sample 500
"""

import argparse
import asyncio
import json
import random
import sys
from pathlib import Path

import httpx
import psycopg

DEFAULT_DATABASE_URL = "postgresql://inventory:inventory@127.0.0.1:5432/inventory"
REQUESTS_FILE = Path(__file__).parent / "out" / "requests.jsonl"


def sample_answered(records: list[dict], size: int, seed: int) -> list[dict]:
    """A random sample of requests that got a real answer the first time round."""
    answered = [record for record in records if record["status"] in (201, 202, 402, 409)]
    return random.Random(seed).sample(answered, min(size, len(answered)))


async def replay(
    base_url: str,
    records: list[dict],
    concurrency: int = 50,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict]:
    """Sends each request again with its original key and body; returns the new replies."""
    gate = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(base_url=base_url, timeout=60, transport=transport) as client:

        async def one(record: dict) -> dict:
            async with gate:
                response = await client.post(
                    "/checkout", json=record["body"], headers={"Idempotency-Key": record["key"]}
                )
            return {"key": record["key"], "status": response.status_code, "response": response.text}

        return await asyncio.gather(*(one(record) for record in records))


def differences(originals: list[dict], replies: list[dict]) -> list[str]:
    """One line per reply that doesn't match its original exactly."""
    by_key = {reply["key"]: reply for reply in replies}
    problems = []
    for original in originals:
        reply = by_key[original["key"]]
        if reply["status"] != original["status"]:
            problems.append(f"{original['key']}: status {original['status']} -> {reply['status']}")
        elif reply["response"] != original["response"]:
            problems.append(f"{original['key']}: same status but a different body")
    return problems


def count_orders(database_url: str) -> int:
    with psycopg.connect(database_url) as conn:
        return conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--database-url", default=DEFAULT_DATABASE_URL)
    parser.add_argument("--sample", type=int, default=500)
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()

    records = [json.loads(line) for line in REQUESTS_FILE.read_text().splitlines()]
    originals = sample_answered(records, args.sample, args.seed)

    orders_before = count_orders(args.database_url)
    replies = asyncio.run(replay(args.base_url, originals))
    orders_after = count_orders(args.database_url)

    problems = differences(originals, replies)
    if orders_after != orders_before:
        problems.append(f"orders went from {orders_before} to {orders_after}")
    statuses: dict[int, int] = {}
    for original in originals:
        statuses[original["status"]] = statuses.get(original["status"], 0) + 1
    print(
        json.dumps(
            {
                "replayed": len(originals),
                "by_original_status": statuses,
                "orders_before": orders_before,
                "orders_after": orders_after,
            },
            indent=2,
        )
    )

    if problems:
        print(f"\nFAIL: {len(problems)} problem(s)")
        for line in problems[:50]:
            print(f"  - {line}")
        sys.exit(1)
    print("\nPASS: every replay matched its original and no new orders were created")


if __name__ == "__main__":
    main()
