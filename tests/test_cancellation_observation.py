"""Strict test-only observation at a real coroutine's Task boundary."""
import asyncio
import sys

import pytest

from tests.cancellation import observe_cancellation, assert_original_cancellation


async def test_original_exception_is_recorded_after_cleanup_before_task_transport():
    original = asyncio.CancelledError("original reason")
    observed, cleanup = [], []
    async def body():
        try:
            raise original
        finally:
            cleanup.append("closed")
    task = asyncio.create_task(observe_cancellation(body(), observed))
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert task.cancelled() and cleanup == ["closed"]
    assert assert_original_cancellation(observed, caught.value, "original reason") is original
    if sys.version_info < (3, 11):
        assert caught.value.args == ()  # Real interpreter transport, not a fallback.
    else:
        assert caught.value is original


@pytest.mark.parametrize("replacement", ["", "second cancellation"])
async def test_cleanup_replacement_cannot_pass_by_searching_old_context(replacement):
    original = asyncio.CancelledError("original reason")
    observed = []
    async def broken_cleanup():
        try:
            raise original
        finally:
            raise asyncio.CancelledError(replacement) if replacement else asyncio.CancelledError()
    task = asyncio.create_task(observe_cancellation(broken_cleanup(), observed))
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert task.cancelled()
    with pytest.raises(AssertionError):
        assert_original_cancellation(observed, caught.value, "original reason")
    assert observed[0][0] is not original


async def test_non_cancellation_failure_is_not_caught_or_relabelled():
    original = ValueError("cleanup failure")
    observed = []
    async def body():
        raise original
    with pytest.raises(ValueError) as caught:
        await observe_cancellation(body(), observed)
    assert caught.value is original and observed == []


def test_unrelated_matching_message_does_not_prove_original_exception():
    original = asyncio.CancelledError("original reason")
    unrelated = asyncio.CancelledError("original reason")
    with pytest.raises(AssertionError):
        assert_original_cancellation([(original, original.args)], unrelated, "original reason")


def test_missing_duplicate_or_mutated_observation_cannot_pass():
    original = asyncio.CancelledError("original reason")
    for observed in ([], [(original, original.args)] * 2):
        with pytest.raises(AssertionError):
            assert_original_cancellation(observed, original, "original reason")
    recorded = [(original, original.args)]
    original.args = ("changed reason",)
    with pytest.raises(AssertionError):
        assert_original_cancellation(recorded, original, "original reason")
