"""Chaos run: kill -9 a replica in the middle of a flash sale, then wait for everything to settle.

  1. starts the load script (5,000 checkouts by default)
  2. a few seconds in, notes what the victim replica is in the middle of,
     then kills it with SIGKILL, so it gets no chance to clean up
  3. optionally starts it again a little later ("R1 after restart")
  4. once the load is done, checks the invariants straight away
  5. then keeps checking until nothing is reserved or stuck, or 6 minutes pass

Run it on a freshly seeded database:

    python -m harness.seed && python -m harness.chaos --victim app1
"""

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from harness.check_invariants import DEFAULT_DATABASE_URL, DEFAULT_SNAPSHOT, find_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
DRAIN_LIMIT_SECONDS = 360


def wait_until(
    check: Callable[[], list[str]],
    timeout: float,
    interval: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[bool, float, list[str]]:
    """Runs check until it reports no problems or time runs out.

    Returns whether it passed, how long it took, and the problems from the last try.
    """
    started = clock()
    while True:
        problems = check()
        elapsed = clock() - started
        if not problems or elapsed >= timeout:
            return not problems, elapsed, problems
        sleep(interval)


def in_flight_on(database_url: str, replica: str) -> dict:
    """What the replica is holding right now: leased orders and unfinished requests."""
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        return conn.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM orders
                WHERE lease_owner = %(r)s AND status IN ('PAYMENT_PENDING', 'PAID'))
                AS leased_orders,
              (SELECT COUNT(*) FROM idempotency_keys
                WHERE owner = %(r)s AND status = 'IN_PROGRESS') AS unfinished_requests
            """,
            {"r": replica},
        ).fetchone()


def compose(*args: str) -> None:
    subprocess.run(["docker", "compose", *args], cwd=REPO_ROOT, check=True, capture_output=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=DEFAULT_DATABASE_URL)
    parser.add_argument("--victim", default="app1")
    parser.add_argument("--checkouts", type=int, default=5000)
    parser.add_argument("--concurrency", type=int, default=200)
    parser.add_argument("--kill-after", type=float, default=4.0)
    parser.add_argument("--restart-after", type=float, default=20.0)
    args = parser.parse_args()

    snapshot = json.loads(DEFAULT_SNAPSHOT.read_text())
    load = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "harness.load",
            "--checkouts",
            str(args.checkouts),
            "--concurrency",
            str(args.concurrency),
            "--run-id",
            f"chaos{int(time.time())}",
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        text=True,
    )

    time.sleep(args.kill_after)
    caught = in_flight_on(args.database_url, args.victim)
    compose("kill", "-s", "SIGKILL", args.victim)
    killed_at = time.monotonic()
    print(f"killed {args.victim} with SIGKILL while it held {json.dumps(caught)}")

    if args.restart_after:
        time.sleep(args.restart_after)
        compose("start", args.victim)
        print(f"restarted {args.victim} {args.restart_after:.0f}s later")

    load_output, _ = load.communicate()
    print(load_output)

    def check(expect_drained: bool) -> list[str]:
        with psycopg.connect(args.database_url, row_factory=dict_row) as conn:
            return find_violations(conn, snapshot, expect_drained)

    right_after = check(expect_drained=False)
    print("invariants right after the load:", "PASS" if not right_after else right_after)

    remaining = max(1.0, DRAIN_LIMIT_SECONDS - (time.monotonic() - killed_at))
    drained, _, problems = wait_until(lambda: check(expect_drained=True), remaining, interval=5)
    since_kill = time.monotonic() - killed_at
    if not drained or right_after:
        print(f"FAIL: not drained {since_kill:.0f}s after the kill: {problems or right_after}")
        sys.exit(1)
    print(f"PASS: drained with every invariant holding, {since_kill:.0f}s after the kill")


if __name__ == "__main__":
    main()
