"""调度只接受已经授权的操作；本文件只测并发、预算和结果交接。"""

from threading import Event

import pytest
from test_document_ai_client import _good, config, resolver, scope
from test_document_ai_client import endpoint as endpoint

from file_toolbox.core.document_ai import prepare_preview, request_suggestions
from file_toolbox.core.document_ai.batch import BatchLimits, BatchRequest, run_batch
from file_toolbox.core.document_ai.errors import (
    AuthenticationFailed,
    RequestCancelled,
    RequestTimeout,
    ServiceUnavailable,
    TemporaryServiceError,
)


def test_shared_request_and_skip_use_no_extra_budget():
    calls = []

    def send(cancel):
        calls.append(1)
        return "ok"

    one = BatchRequest(("task", "context A"), send)
    other = BatchRequest(("task", "context B"), send)
    results = run_batch([one, one, other, one], BatchLimits(1, 1), skip={3})
    assert [r.status for r in results] == ["success", "shared", "failed", "skipped"]
    assert results[1].value == "ok" and results[2].error == "budget"
    assert sum(r.attempts for r in results) == len(calls) == 1


@pytest.mark.parametrize(("status", "attempts"), [(429, 2), (401, 1), (302, 1)])
def test_backoff_replays_only_the_confirmed_request(endpoint, status, attempts):
    url, state = endpoint
    replies = iter([(status, b""), _good()])
    state["chat"] = lambda handler: next(replies)
    cfg, data = config(url), scope()
    approved = prepare_preview(cfg, data)

    def send(cancel):
        return request_suggestions(
            cfg, data, approved, cancel=cancel, credential_resolver=resolver([])
        )

    job = BatchRequest((url, approved.body_json), send)
    result, duplicate = run_batch([job, job], BatchLimits(2, 2, retries=1))
    assert len(state["requests"]) == attempts == result.attempts
    assert all(r[3] == approved.body_json.encode() for r in state["requests"])
    assert duplicate.attempts == 0
    if status == 429:
        assert (result.status, duplicate.status) == ("success", "shared")
    else:
        assert result.status == duplicate.status == "failed"


def test_limits_apply_to_in_flight_work_and_cancel_discards_late_success():
    first, second, cancelled = Event(), Event(), Event()
    calls = []

    def request(i):
        def send(cancel):
            calls.append(i)
            (first if i == 0 else second).set()
            assert first.wait(3) and second.wait(3)
            cancelled.set()
            return i

        return BatchRequest((str(i),), send)

    results = run_batch([request(i) for i in range(5)], BatchLimits(2, 5), cancel=cancelled.is_set)
    assert sorted(calls) == [0, 1]
    assert [r.status for r in results] == ["cancelled"] * 5


@pytest.mark.parametrize(
    ("failure", "attempts"),
    [
        (AuthenticationFailed, 1),
        (ServiceUnavailable, 1),
        (RequestCancelled, 1),
        (TemporaryServiceError, 2),
        (RequestTimeout, 2),
    ],
)
def test_retry_only_temporary_faults_within_total_budget(failure, attempts):
    calls = []

    def send(cancel):
        calls.append(1)
        raise failure()

    (result,) = run_batch([BatchRequest(("test",), send)], BatchLimits(1, 2, retries=2))
    assert result.status == ("cancelled" if failure is RequestCancelled else "failed")
    assert result.attempts == len(calls) == attempts


def test_state_rechecked_for_cache_and_send_and_before_saving():
    fresh = [True]
    saved = []

    def send(cancel):
        fresh[0] = False
        return "stale"

    one = BatchRequest(("one",), send, current=lambda: fresh[0], save=saved.append)
    two = BatchRequest(("two",), send, current=lambda: fresh[0], load=lambda: "cached")
    outcomes = run_batch([one, two], BatchLimits(1, 2))
    assert saved == [] and all(r.error == "stale" and r.value is None for r in outcomes)
    assert [r.attempts for r in outcomes] == [1, 0]


def test_handoff_drops_superseded_results_even_after_another_item_finishes():
    changed = Event()
    first = BatchRequest(("a",), lambda cancel: "old", current=lambda: not changed.is_set())
    second = BatchRequest(("b",), lambda cancel: changed.set() or "new")
    a, b = run_batch([first, second], BatchLimits(1, 2))
    assert a.error == "stale" and a.value is None and a.attempts == 1
    assert b.value == "new"


def test_handoff_does_not_expose_value_invalidated_during_save():
    changed = Event()
    request = BatchRequest(
        ("a",),
        lambda cancel: "old",
        current=lambda: not changed.is_set(),
        save=lambda value: changed.set(),
    )
    (a,) = run_batch([request], BatchLimits(1, 1))
    assert a.status == "failed" and a.error == "stale" and a.value is None


def test_handoff_preserves_success_when_cancel_arrives_after_save():
    stop = Event()
    first = BatchRequest(("a",), lambda cancel: "done", save=lambda value: stop.set())
    second = BatchRequest(("b",), lambda cancel: "not sent")
    a, b = run_batch([first, second], BatchLimits(1, 2), cancel=stop.is_set)
    assert a.status == "success" and a.value == "done"
    assert b.status == "cancelled" and b.attempts == 0


def test_cache_hit_and_completed_work_survive_failure():
    saved = {}
    count = []

    def send(cancel):
        count.append(1)
        return "accepted"

    def offline(cancel):
        raise ServiceUnavailable()

    def remember(value):
        saved["one"] = value

    one = BatchRequest(("one",), send, load=lambda: saved.get("one"), save=remember)
    bad = BatchRequest(("bad",), offline)
    assert [r.status for r in run_batch([one, bad], BatchLimits(1, 2))] == ["success", "failed"]
    assert [r.status for r in run_batch([one, bad], BatchLimits(1, 1))] == ["hit", "failed"]
    assert count == [1]
