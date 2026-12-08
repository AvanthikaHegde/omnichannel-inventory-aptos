"""Load script behaviour: fixed carts per seed, and retries that keep the same key."""

import httpx
import pytest

from harness.load import checkout, make_carts, percentile, report, should_retry

SKUS = [f"SKU{i:02d}" for i in range(1, 51)]


def test_same_seed_gives_the_same_carts_and_unique_keys():
    first = make_carts(500, SKUS, seed=3, run_id="r")
    assert first == make_carts(500, SKUS, seed=3, run_id="r")
    assert len({key for key, _ in first}) == 500


def test_carts_have_one_to_three_distinct_lines():
    for _, body in make_carts(500, SKUS, seed=3, run_id="r"):
        skus = [line["sku"] for line in body["lines"]]
        assert 1 <= len(skus) <= 3
        assert len(set(skus)) == len(skus)
        assert all(1 <= line["qty"] <= 2 for line in body["lines"])


@pytest.mark.parametrize(
    ("status", "text", "expected"),
    [
        (None, "ConnectError", True),
        (502, "bad gateway", True),
        (504, "", True),
        (409, '{"error":"REQUEST_IN_PROGRESS"}', True),
        (409, '{"error":"OUT_OF_STOCK"}', False),
        (201, "{}", False),
        (402, "{}", False),
        (202, "{}", False),
    ],
)
def test_only_missing_answers_are_retried(status, text, expected):
    assert should_retry(status, text) is expected


async def test_retries_through_a_dead_replica_with_the_same_key():
    """Two failures (dropped connection, then 502), then the real answer."""
    seen_keys = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.headers["Idempotency-Key"])
        if len(seen_keys) == 1:
            raise httpx.ConnectError("replica gone")
        if len(seen_keys) == 2:
            return httpx.Response(502)
        return httpx.Response(201, json={"status": "CONFIRMED"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://t") as c:
        result = await checkout(c, "k-1", {"lines": []}, backoff=0)

    assert (result.status, result.attempts) == (201, 3)
    assert seen_keys == ["k-1", "k-1", "k-1"]


async def test_gives_up_after_the_attempt_limit():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(503)), base_url="http://t"
    ) as client:
        result = await checkout(client, "k-2", {}, backoff=0)
    assert (result.status, result.attempts) == (503, 6)


def test_percentiles_and_report():
    assert percentile([], 95) == 0.0
    assert percentile([float(n) for n in range(1, 101)], 95) == 95.0
    assert percentile([0.5], 99) == 0.5
    summary = report([], 1.0)
    assert summary["checkouts"] == 0 and summary["status_codes"] == {}
