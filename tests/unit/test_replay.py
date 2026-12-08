"""Replay check logic: what gets sampled, what gets resent, and what counts as a mismatch."""

import json

import httpx

from harness.replay import differences, replay, sample_answered


def _record(key: str, status: int, response: str = "{}") -> dict:
    return {
        "key": key,
        "body": {"lines": [{"sku": "A", "qty": 1}]},
        "status": status,
        "response": response,
    }


def test_only_requests_with_a_real_answer_are_sampled():
    records = [_record("a", 201), _record("b", 0), _record("c", 503), _record("d", 409)]
    assert {r["key"] for r in sample_answered(records, 10, seed=1)} == {"a", "d"}


def test_sample_is_fixed_by_the_seed_and_capped_at_the_size():
    records = [_record(f"k{i}", 201) for i in range(100)]
    first = sample_answered(records, 20, seed=4)
    assert first == sample_answered(records, 20, seed=4)
    assert len(first) == 20


def test_identical_replies_have_no_differences():
    originals = [_record("a", 201, '{"order_id":"1"}'), _record("b", 409)]
    replies = [
        {"key": r["key"], "status": r["status"], "response": r["response"]} for r in originals
    ]
    assert differences(originals, replies) == []


def test_changed_status_or_body_is_reported():
    originals = [_record("a", 201, '{"order_id":"1"}'), _record("b", 202, '{"x":1}')]
    replies = [
        {"key": "a", "status": 201, "response": '{"order_id":"2"}'},
        {"key": "b", "status": 201, "response": '{"x":1}'},
    ]
    assert differences(originals, replies) == [
        "a: same status but a different body",
        "b: status 202 -> 201",
    ]


async def test_replay_resends_the_original_key_and_body():
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.headers["Idempotency-Key"], json.loads(request.content)))
        return httpx.Response(201, text='{"same":true}')

    originals = [_record("k-1", 201), _record("k-2", 409)]

    replies = await replay("http://t", originals, transport=httpx.MockTransport(handler))

    assert sent == [(r["key"], r["body"]) for r in originals]
    assert [reply["status"] for reply in replies] == [201, 201]
