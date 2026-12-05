"""Observe the tested coroutine before asyncio's version-dependent Task transport."""
import asyncio
import sys


async def observe_cancellation(awaitable, observed):
    try:
        return await awaitable
    except asyncio.CancelledError as error:
        observed.append((error, tuple(error.args)))
        raise


def assert_original_cancellation(observed, escaped, message):
    """Require the original reason, not an old reason buried by bad cleanup."""
    assert len(observed) == 1
    original, args = observed[0]
    assert args == original.args == (message,)
    assert isinstance(escaped, asyncio.CancelledError)
    # Python 3.10 wraps cancellation in a fresh, empty exception at Task
    # boundaries. Observe BEFORE that boundary; never accept empty inner args.
    if sys.version_info >= (3, 11):
        assert escaped.args == original.args
    chain, pending = [], [escaped]
    while pending:
        error = pending.pop()
        if any(error is item for item in chain):
            continue
        chain.append(error)
        pending.extend(link for link in (error.__cause__, error.__context__) if link is not None)
    assert any(error is original for error in chain)
    return original
