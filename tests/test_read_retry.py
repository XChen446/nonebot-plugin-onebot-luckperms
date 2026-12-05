"""Deterministic failure injection, no official HTTP or JVM execution."""
import asyncio
import errno
from email.utils import formatdate
import importlib.util
import math
import socket
from pathlib import Path
import ssl

import aiohttp
import pytest

from nonebot_plugin_onebot_luckperms.standalone.retry import (
    ReadRetryBudgetAsync, ReadRetryExhausted, retryable_transport,
)
from nonebot_plugin_onebot_luckperms.standalone import download as dl
from tests.test_standalone_download import artifact, JAR
from tests.cancellation import observe_cancellation, assert_original_cancellation


class Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []
    def __call__(self):
        return self.now
    async def sleep(self, delay):
        self.sleeps.append(delay)
        self.now += delay
    def budget(self, **kwargs):
        # Historical deadline cases model the explicit 120-second Probe policy.
        kwargs.setdefault("timeout", 120)
        return ReadRetryBudgetAsync(clock=self, wall_clock=lambda: 1700000000,
                                    sleep=self.sleep, rng=lambda: 0, **kwargs)


class Response:
    def __init__(self, data=b"ok", *, status=200, headers=None, error=None):
        self.status, self.headers = status, headers or {}
        self.content_length = None
        self.data, self.error, self.closed = data, error, False
        self.content = self
    async def iter_chunked(self, _):
        yield self.data
        if self.error:
            raise self.error
    def close(self):
        self.closed = True
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        self.close()


class Session:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []
    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_status_then_success_closed_before_sleep(status):
    clock = Clock()
    bad = Response(status=status, headers={"Retry-After": "3"})
    budget = clock.budget()
    original = budget.sleep
    async def sleep(delay):
        assert bad.closed
        await original(delay)
    budget.sleep = sleep
    session = Session([bad, Response()])
    assert await dl._bytes(session, "https://ghcr.io/token", budget=budget) == b"ok"
    assert len(session.calls) == 2 and clock.sleeps == [3]
    assert budget.stats == {"requests": 2, "retries": 1, "reasons": {f"http_{status}": 1}}


async def test_status_body_failures_share_four_attempts_not_nested():
    clock = Clock()
    session = Session([Response(status=503), Response(error=aiohttp.ClientPayloadError()),
                       aiohttp.ServerDisconnectedError(), Response(status=429)])
    with pytest.raises(dl.ArtifactError, match="read_attempt_budget"):
        await dl._bytes(session, "https://ghcr.io/token", budget=clock.budget())
    assert len(session.calls) == 4 and clock.sleeps == [1, 2, 4]


@pytest.mark.parametrize("after", ["121", "999999999999999999999999999", formatdate(1700000121, usegmt=True)])
async def test_retry_after_above_budget_never_truncated(after):
    clock = Clock()
    response = Response(status=429, headers={"Retry-After": after})
    session = Session([response])
    with pytest.raises(dl.ArtifactError, match="read_deadline"):
        await dl._bytes(session, "https://ghcr.io/token", budget=clock.budget())
    assert len(session.calls) == 1 and not clock.sleeps and response.closed


async def test_http_date_priority_and_equal_full_jitter():
    clock = Clock()
    budget = clock.budget()
    op = budget.operation()
    await op.retry(status=503, retry_after=formatdate(1700000040, usegmt=True))
    assert clock.sleeps == [40]  # Above 30s cap, not truncated.
    await op.retry(status=503)
    assert clock.sleeps == [40, 2]
    full = clock.budget(jitter="full")
    await full.operation().retry()
    assert clock.sleeps[-1] == 0


@pytest.mark.parametrize("error", [aiohttp.ClientPayloadError(), aiohttp.ServerDisconnectedError(),
                                    aiohttp.SocketTimeoutError(), aiohttp.ConnectionTimeoutError(),
                                    aiohttp.ClientConnectionResetError()])
async def test_confirmed_transient_retry_whole_bytes(error):
    session = Session([Response(b"partial", error=error), Response(b"complete")])
    assert await dl._bytes(session, "https://ghcr.io/token", budget=Clock().budget()) == b"complete"
    assert len(session.calls) == 2


@pytest.mark.parametrize("error", [ValueError("security"), OSError(errno.ENOSPC, "disk"),
                                    aiohttp.ClientError(), asyncio.TimeoutError(),
                                    ssl.SSLCertVerificationError(),
                                    aiohttp.ClientConnectorDNSError(None, OSError(errno.EHOSTUNREACH, "dns")),
                                    aiohttp.ClientConnectorCertificateError(None, ssl.CertificateError())])
async def test_permanent_unknown_fail_fast(error):
    assert not retryable_transport(error)
    session = Session([error])
    with pytest.raises(type(error)):
        await dl._bytes(session, "https://ghcr.io/token", budget=Clock().budget())
    assert len(session.calls) == 1


@pytest.mark.parametrize("code,expected", [(errno.ECONNREFUSED, True), (errno.ETIMEDOUT, True), (errno.EINVAL, False)])
def test_connect_errno_allowlist(code, expected):
    assert retryable_transport(aiohttp.ClientConnectorError(None, OSError(code, "network"))) is expected


async def test_shared_request_budget_includes_redirects_and_token():
    clock = Clock()
    budget = clock.budget(max_requests=4)
    session = Session([Response(), Response(status=307, headers={"Location": "https://pkg-containers.githubusercontent.com/a"}),
                       Response(status=503), Response()])
    await dl._bytes(session, "https://ghcr.io/token", budget=budget)
    op = budget.operation()
    await budget.run(lambda operation: dl._response(session, "https://ghcr.io/blob", blob=True, operation=operation))
    with pytest.raises(ReadRetryExhausted, match="read_request_budget"):
        await dl._bytes(session, "https://ghcr.io/token", budget=budget)
    assert len(session.calls) == budget.requests == 4


async def test_deadline_does_not_reset_and_smaller_parent_wins():
    clock = Clock()
    budget = clock.budget(timeout=600, deadline=5)
    assert budget.remaining == 5
    await dl._bytes(Session([Response(status=503), Response()]), "https://ghcr.io/token", budget=budget)
    clock.now = 4
    with pytest.raises(dl.ArtifactError, match="read_deadline"):
        await dl._bytes(Session([Response(status=503)]), "https://ghcr.io/token", budget=budget)
    assert clock.sleeps == [1]
    assert Clock().budget(timeout=600).remaining == 120


async def test_blob_interruption_truncates_rehashes_same_digest(tmp_path):
    pin, _, _, layer = artifact()
    clock = Clock()
    first = Response(layer[:len(layer)//2], error=aiohttp.ClientPayloadError())
    session = Session([first, Response(layer)])
    path = tmp_path / ".layer-owned"
    path.write_bytes(b"stale longer bytes" * 100)
    await dl._blob(session, "https://ghcr.io/blobs/" + pin.layer_digest, pin, path,
                   token="secret", budget=clock.budget())
    assert path.read_bytes() == layer and first.closed
    assert len(session.calls) == 2 and session.calls[0][0] == session.calls[1][0]
    await dl._extract(path, pin, tmp_path / "jar")
    assert (tmp_path / "jar").read_bytes() == JAR


async def test_cancel_backoff_propagates():
    entered = asyncio.Event()
    async def sleep(_):
        entered.set()
        await asyncio.Event().wait()
    budget = ReadRetryBudgetAsync(sleep=sleep)
    session = Session([Response(status=503)])
    task = asyncio.create_task(dl._bytes(session, "https://ghcr.io/token", budget=budget))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(session.calls) == 1


def load_probe():
    spec = importlib.util.spec_from_file_location("_retry_test_probe", Path(__file__).resolve().parents[1] / "scripts/check-upstream.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProbeSession(Session):
    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        return response


async def test_probe_same_policy_body_and_status_retry():
    probe = load_probe()
    clock = Clock()
    session = ProbeSession([Response(status=502), Response(b"partial", error=aiohttp.ClientPayloadError()), Response(b"done")])
    transport = probe.Transport(session, budget=clock.budget())
    assert await transport.get(probe.TOKEN_URL) == (b"done", None)
    assert len(session.calls) == 3 and transport.budget.requests == 3
    assert session._retry_connection is False
    assert all("Authorization" not in call[1]["headers"] for call in session.calls)


@pytest.mark.parametrize("kwargs", [{"timeout": True}, {"max_attempts": 1.5}, {"max_requests": True},
                                    {"deadline": float("nan")}, {"base": float("inf")}, {"cap": -1}])
def test_invalid_policy_fails_closed(kwargs):
    with pytest.raises(ValueError):
        ReadRetryBudgetAsync(**kwargs)


async def test_nonfinite_rng_fail_closed():
    budget = ReadRetryBudgetAsync(rng=lambda: float("nan"))
    with pytest.raises(ReadRetryExhausted, match="read_invalid_jitter"):
        await budget.operation().retry()
    assert budget.retries == 0


def test_old_aiohttp_missing_new_exceptions(monkeypatch):
    import socket
    monkeypatch.delattr(aiohttp, "ClientConnectorDNSError")
    monkeypatch.delattr(aiohttp, "ClientConnectionResetError")
    assert retryable_transport(aiohttp.ServerDisconnectedError())
    assert retryable_transport(aiohttp.ClientOSError(errno.ECONNRESET, "reset"))
    assert not retryable_transport(aiohttp.ClientConnectorError(None, socket.gaierror(-2, "dns")))
    assert not retryable_transport(aiohttp.ClientConnectorCertificateError(None, ssl.CertificateError()))


async def test_huge_retry_after_not_treated_as_invalid_jitter():
    clock = Clock()
    budget = clock.budget()
    with pytest.raises(ReadRetryExhausted, match="read_deadline"):
        await budget.operation().retry(status=429, retry_after="9" * 1000)
    assert clock.sleeps == []


@pytest.mark.parametrize("probe_mode", [False, True])
async def test_body_retry_after_crosshost_never_restores_auth(probe_mode, tmp_path):
    storage = "https://pkg-containers.githubusercontent.com/blob"
    pin, _, _, layer = artifact()
    responses = [Response(status=307, headers={"Location": storage}),
                 Response(layer[:3], error=aiohttp.ClientPayloadError()),
                 Response(status=307, headers={"Location": storage}), Response(layer)]
    budget = Clock().budget()
    if probe_mode:
        session = ProbeSession(responses)
        probe = load_probe()
        assert (await probe.Transport(session, budget=budget).get("https://ghcr.io/blob", token="secret", blob=True))[0] == layer
    else:
        session = Session(responses)
        await dl._blob(session, "https://ghcr.io/blob", pin, tmp_path / "layer", token="secret", budget=budget)
    assert len(session.calls) == 4
    assert "Authorization" in session.calls[0][1]["headers"]
    assert all("Authorization" not in call[1]["headers"] for call in session.calls[1:])


@pytest.mark.parametrize("phase", ["body", "backoff"])
async def test_full_download_cancel_cleanup_preserves_old_and_other(monkeypatch, tmp_path, phase):
    pin, index, manifest, layer = artifact()
    entered = asyncio.Event()
    class Stalled(Response):
        async def iter_chunked(self, _):
            yield layer[:3]
            entered.set()
            await asyncio.Event().wait()
    blob = Stalled() if phase == "body" else Response(status=503)
    session = Session([Response(b'{"token":"test"}'), Response(index), Response(manifest), blob])
    session._retry_connection = True
    class Context:
        async def __aenter__(self):
            return session
        async def __aexit__(self, *args):
            pass
    monkeypatch.setattr(dl.aiohttp, "ClientSession", lambda **kwargs: Context())
    async def sleep(_):
        entered.set()
        await asyncio.Event().wait()
    factory = dl.ReadRetryBudgetAsync
    monkeypatch.setattr(dl, "ReadRetryBudgetAsync", lambda **kwargs: factory(sleep=sleep, **kwargs))
    target, other = tmp_path / "old.jar", tmp_path / ".jar-other"
    target.write_bytes(b"OLD")
    other.write_bytes(b"OTHER")
    task = asyncio.create_task(dl.download_artifact(pin, target))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert target.read_bytes() == b"OLD" and other.read_bytes() == b"OTHER"
    assert sorted(path.name for path in tmp_path.iterdir()) == [".jar-other", "old.jar"]
    assert len(session.calls) == 4 and blob.closed
    assert session._retry_connection is False


async def test_full_download_partial_then_success_atomic(monkeypatch, tmp_path):
    pin, index, manifest, layer = artifact()
    session = Session([Response(b'{"token":"test"}'), Response(index), Response(manifest),
                       Response(layer[:5], error=aiohttp.ClientPayloadError()), Response(layer)])
    class Context:
        async def __aenter__(self):
            return session
        async def __aexit__(self, *args):
            pass
    monkeypatch.setattr(dl.aiohttp, "ClientSession", lambda **kwargs: Context())
    budget = Clock().budget()
    monkeypatch.setattr(dl, "ReadRetryBudgetAsync", lambda **kwargs: budget)
    target = tmp_path / "old.jar"
    target.write_bytes(b"OLD")
    await dl.download_artifact(pin, target)
    assert target.read_bytes() == JAR
    assert list(tmp_path.iterdir()) == [target]
    assert len(session.calls) == budget.requests == 5


async def test_full_download_body_exhaustion_no_publish(monkeypatch, tmp_path):
    pin, index, manifest, layer = artifact()
    session = Session([Response(b'{"token":"test"}'), Response(index), Response(manifest)] +
                      [Response(layer[:5], error=aiohttp.ClientPayloadError()) for _ in range(4)])
    class Context:
        async def __aenter__(self):
            return session
        async def __aexit__(self, *args):
            pass
    monkeypatch.setattr(dl.aiohttp, "ClientSession", lambda **kwargs: Context())
    budget = Clock().budget()
    monkeypatch.setattr(dl, "ReadRetryBudgetAsync", lambda **kwargs: budget)
    target = tmp_path / "old.jar"
    target.write_bytes(b"OLD")
    with pytest.raises(dl.ArtifactError, match="read_attempt_budget"):
        await dl.download_artifact(pin, target)
    assert target.read_bytes() == b"OLD" and list(tmp_path.iterdir()) == [target]
    assert len(session.calls) == budget.requests == 7


@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_transient_status_exhaustion_exact_four(status):
    clock = Clock()
    budget = clock.budget()
    session = Session([Response(status=status) for _ in range(4)])
    with pytest.raises(dl.ArtifactError, match="read_attempt_budget"):
        await dl._bytes(session, "https://ghcr.io/token", budget=budget)
    assert len(session.calls) == budget.requests == 4
    assert budget.retries == 3 and clock.sleeps == [1, 2, 4]


async def test_body_filesystem_failure_not_retried(tmp_path):
    pin, _, _, layer = artifact()
    session = Session([Response(layer)])
    with pytest.raises(dl.ArtifactError, match="filesystem failure"):
        await dl._blob(session, "https://ghcr.io/blob", pin, tmp_path / "missing" / "temp",
                       token="secret", budget=Clock().budget())
    assert len(session.calls) == 1


async def test_default_total_request_ceiling_32():
    budget = Clock().budget()
    session = Session([Response() for _ in range(32)])
    for _ in range(32):
        await dl._bytes(session, "https://ghcr.io/token", budget=budget)
    with pytest.raises(ReadRetryExhausted, match="read_request_budget"):
        await dl._bytes(session, "https://ghcr.io/token", budget=budget)
    assert len(session.calls) == budget.requests == 32


async def test_response_body_deadline_and_no_retry():
    clock = Clock()
    class Expired(Response):
        async def iter_chunked(self, _):
            clock.now = 121
            yield b"late"
    response = Expired()
    session = Session([response])
    with pytest.raises(ReadRetryExhausted, match="read_deadline"):
        await dl._bytes(session, "https://ghcr.io/token", budget=clock.budget())
    assert response.closed and len(session.calls) == 1


@pytest.mark.parametrize("after", ["-1", "nan", "garbage", "", "Tue, 14 Nov 2023 22:13:20", "x" * 129])
async def test_explicit_invalid_retry_after_fail_closed(after):
    clock = Clock()
    session = Session([Response(status=503, headers={"Retry-After": after})])
    with pytest.raises(dl.ArtifactError, match="read_retry_after_invalid"):
        await dl._bytes(session, "https://ghcr.io/token", budget=clock.budget())
    assert len(session.calls) == 1 and clock.sleeps == []


async def test_past_valid_http_date_zero_delay():
    clock = Clock()
    budget = clock.budget()
    await budget.operation().retry(status=429, retry_after=formatdate(1699999999, usegmt=True))
    assert clock.sleeps == [0]


@pytest.mark.parametrize("timeout", [None, 120])
@pytest.mark.parametrize("cleanup_error", [ValueError("cleanup"), aiohttp.ClientPayloadError("cleanup")])
async def test_cancel_child_cleanup_error_preserves_caller_cancel(cleanup_error, timeout):
    entered = asyncio.Event()
    cleaned = asyncio.Event()
    calls = []
    budget = Clock().budget(timeout=timeout)
    async def action(operation):
        calls.append(operation)
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            cleaned.set()
            raise cleanup_error
    caller = asyncio.create_task(budget.run(action))
    await entered.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert cleaned.is_set()
    assert len(calls) == 1 and budget.retries == 0


@pytest.mark.parametrize("timeout", [None, 120])
@pytest.mark.parametrize("child_error", [ValueError("terminal"), aiohttp.ClientPayloadError("terminal")])
async def test_same_tick_cancel_already_failed_child_retrieves_exception(child_error, timeout):
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    unhandled, children, calls = [], [], []
    budget = Clock().budget(timeout=timeout)
    caller = None
    async def action(operation):
        calls.append(operation)
        children.append(asyncio.current_task())
        # Cancel the parent in the same loop tick in which the child fails.
        # The parent is suspended in asyncio.wait and must drain this error,
        # not classify a cleanup/terminal error as a fresh retry.
        caller.cancel()
        raise child_error
    loop.set_exception_handler(lambda _, context: unhandled.append(context))
    try:
        caller = asyncio.create_task(budget.run(action))
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert len(calls) == 1 and budget.retries == 0
        assert len(children) == 1 and children[0].done()
        # Task's pending-unretrieved flag is cleared by the policy's gather,
        # without the test calling exception() and hiding a retrieval bug.
        assert children[0]._log_traceback is False
        children.clear()
        await asyncio.sleep(0)
        assert unhandled == []
    finally:
        loop.set_exception_handler(previous)


@pytest.mark.parametrize("kwargs", [
    {"deadline_cap": True}, {"deadline_cap": 0}, {"deadline_cap": 601},
    {"deadline_cap": float("inf")}, {"deadline_cap": float("nan")},
    {"rate_limit_delays": [20, 40, 60]}, {"rate_limit_delays": ()},
    {"rate_limit_delays": (20, 40)}, {"rate_limit_delays": (20, 40, 60, 80)},
    {"rate_limit_delays": (True, 40, 60)}, {"rate_limit_delays": (20.0, 40, 60)},
    {"rate_limit_delays": (0, 40, 60)}, {"rate_limit_delays": (-1, 40, 60)},
    {"rate_limit_delays": (20, float("nan"), 60)}, {"rate_limit_delays": (20, 40, 601)},
    {"jitter": []}, {"timeout": 10 ** 1000}, {"clock": lambda: float("nan")},
])
def test_optional_rate_limit_policy_strict_invalid(kwargs):
    with pytest.raises(ValueError):
        ReadRetryBudgetAsync(**kwargs)


def test_optional_deadline_cap_does_not_change_generic_default():
    clock = Clock()
    assert clock.budget(timeout=600).remaining == 120
    assert clock.budget(timeout=240, deadline_cap=600).remaining == 240
    assert clock.budget(timeout=1000, deadline_cap=600).remaining == 600
    assert clock.budget(timeout=240, deadline_cap=600, deadline=100).remaining == 100


@pytest.mark.parametrize("status", [403, 429])
async def test_opt_in_rate_schedule_exact_and_exhaustion(status):
    clock = Clock()
    budget = clock.budget(timeout=240, deadline_cap=600, rate_limit_delays=(20, 40, 60))
    op = budget.operation()
    for _ in range(3):
        budget.request()
        await op.retry(status=status)
    budget.request()
    with pytest.raises(ReadRetryExhausted, match="read_attempt_budget"):
        await op.retry(status=status)
    assert clock.sleeps == [20, 40, 60] and budget.requests == 4
    assert budget.stats == {"requests": 4, "retries": 3, "reasons": {f"http_{status}": 3}}


@pytest.mark.parametrize("status", [403, 429])
async def test_opt_in_rate_retry_after_max_sequence_not_jitter(status):
    clock = Clock()
    budget = clock.budget(timeout=240, deadline_cap=600, rate_limit_delays=(20, 40, 60))
    budget.rng = lambda: pytest.fail("scheduled rate limits must not use jitter")
    op = budget.operation()
    await op.retry(status=status, retry_after="1")
    await op.retry(status=status, retry_after="50")
    await op.retry(status=status, retry_after=formatdate(1700000005, usegmt=True))
    assert clock.sleeps == [20, 50, 60]


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("after", ["invalid", "nan", "-1", "", "x" * 129])
async def test_opt_in_rate_invalid_header_no_schedule_fallback(status, after):
    clock = Clock()
    budget = clock.budget(timeout=240, deadline_cap=600, rate_limit_delays=(20, 40, 60))
    with pytest.raises(ReadRetryExhausted, match="read_retry_after_invalid"):
        await budget.operation().retry(status=status, retry_after=after)
    assert clock.sleeps == [] and budget.retries == 0


@pytest.mark.parametrize("timeout,after", [(20, None), (240, "240"), (240, "300")])
async def test_opt_in_rate_wait_cannot_be_truncated(timeout, after):
    clock = Clock()
    budget = clock.budget(timeout=timeout, deadline_cap=600, rate_limit_delays=(20, 40, 60))
    with pytest.raises(ReadRetryExhausted, match="read_deadline"):
        await budget.operation().retry(status=403, retry_after=after)
    assert not clock.sleeps and budget.retries == 0


async def test_opt_in_rate_schedule_still_503_jitter_and_generic_403_permanent():
    clock = Clock()
    budget = clock.budget(timeout=240, deadline_cap=600, rate_limit_delays=(20, 40, 60))
    await budget.operation().retry(status=503)
    assert clock.sleeps == [1]
    session = Session([Response(status=403)])
    with pytest.raises(dl.ArtifactError):
        await dl._bytes(session, "https://ghcr.io/token", budget=budget)
    assert len(session.calls) == 1 and clock.sleeps == [1]


async def test_opt_in_rate_cancel_drain_cleanup_error_retains_cancel():
    entered, cleaned = asyncio.Event(), asyncio.Event()
    async def sleep(_):
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            cleaned.set()
            raise ValueError("invalid cleanup")
    budget = ReadRetryBudgetAsync(timeout=240, deadline_cap=600,
        rate_limit_delays=(20, 40, 60), sleep=sleep)
    async def action(op): await op.retry(status=403)
    caller = asyncio.create_task(budget.run(action))
    await entered.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError): await caller
    assert cleaned.is_set() and budget.retries == 1


@pytest.mark.parametrize("elapsed", [3601, 7 * 86400])
async def test_default_budget_has_no_timer_or_clock_postcheck(monkeypatch, elapsed):
    clock = Clock()
    budget = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rng=lambda: 0)
    assert budget.deadline is None and budget.remaining == math.inf
    original_wait = asyncio.wait
    async def wait(tasks, **kwargs):
        assert "timeout" not in kwargs
        return await original_wait(tasks, **kwargs)
    monkeypatch.setattr(asyncio, "wait", wait)
    class Slow(Response):
        async def iter_chunked(self, _):
            clock.now = elapsed
            yield b"done"
    assert await dl._bytes(Session([Slow()]), "https://ghcr.io/token", budget=budget) == b"done"
    assert budget.remaining == math.inf and budget.requests == 1
    # No deadline means even remaining/request/run cannot read elapsed time.
    budget.clock = lambda: pytest.fail("default download must not compare time")
    assert budget.remaining == math.inf
    assert await dl._bytes(Session([Response()]), "https://ghcr.io/token", budget=budget) == b"ok"


async def test_default_retry_after_days_not_capped_and_schedule_opt_in():
    clock = Clock()
    budget = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rng=lambda: 0)
    session = Session([Response(status=429, headers={"Retry-After": "172800"}), Response()])
    assert await dl._bytes(session, "https://ghcr.io/token", budget=budget) == b"ok"
    assert clock.sleeps == [172800] and budget.deadline is None
    scheduled = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rate_limit_delays=(20, 40, 60))
    operation = scheduled.operation()
    for status in (403, 429, 403):
        await operation.retry(status=status)
    assert clock.sleeps == [172800, 20, 40, 60] and scheduled.deadline is None


_RESET_ERRORS = [
    ConnectionResetError(errno.ECONNRESET, "reset"),
    ConnectionAbortedError(errno.ECONNABORTED, "aborted"),
    BrokenPipeError(errno.EPIPE, "broken pipe"),
    OSError(errno.ECONNRESET, "reset"),
    aiohttp.ClientConnectionResetError(),
    aiohttp.ClientOSError(errno.ECONNRESET, "reset"),
    aiohttp.ClientOSError(errno.ECONNABORTED, "aborted"),
    aiohttp.ClientConnectorError(None, OSError(errno.ECONNRESET, "reset")),
]
_windows_reset = getattr(errno, "WSAECONNRESET", getattr(socket, "WSAECONNRESET", None))
if _windows_reset is not None:
    _RESET_ERRORS.extend([ConnectionResetError(_windows_reset, "windows reset"),
                          aiohttp.ClientOSError(_windows_reset, "windows reset")])


@pytest.mark.parametrize("error", _RESET_ERRORS)
@pytest.mark.parametrize("phase", ["connect", "read"])
@pytest.mark.parametrize("blob", [False, True])
async def test_reset_retry_connect_read_whole_body_then_success(error, phase, blob, tmp_path):
    pin, _, _, layer = artifact()
    clock = Clock()
    budget = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rng=lambda: 0)
    first = error if phase == "connect" else Response(layer[:5], error=error)
    session = Session([first, Response(layer)])
    if blob:
        path = tmp_path / "layer"
        path.write_bytes(b"stale much longer data" * 100)
        await dl._blob(session, "https://ghcr.io/blob", pin, path, token=None, budget=budget)
        assert path.read_bytes() == layer
    else:
        assert await dl._bytes(session, "https://ghcr.io/token", budget=budget) == layer
    assert len(session.calls) == 2 and clock.sleeps == [1]
    assert budget.stats == {"requests": 2, "retries": 1, "reasons": {"transport": 1}}
    if phase == "read":
        assert first.closed


@pytest.mark.parametrize("phase", ["connect", "read"])
@pytest.mark.parametrize("blob", [False, True])
async def test_reset_exact_four_attempt_limit(phase, blob, tmp_path):
    pin, _, _, layer = artifact()
    clock = Clock()
    budget = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rng=lambda: 0)
    responses = [ConnectionResetError(errno.ECONNRESET, "private exception payload")
                 if phase == "connect" else Response(layer[:5], error=ConnectionResetError(errno.ECONNRESET, "private"))
                 for _ in range(4)]
    session = Session(responses)
    with pytest.raises(ReadRetryExhausted, match="^read_attempt_budget$"):
        if blob:
            await dl._blob(session, "https://ghcr.io/blob", pin, tmp_path / "layer", token=None, budget=budget)
        else:
            await dl._bytes(session, "https://ghcr.io/token", budget=budget)
    assert len(session.calls) == 4 and clock.sleeps == [1, 2, 4]
    assert budget.stats == {"requests": 4, "retries": 3, "reasons": {"transport": 3}}
    if phase == "read":
        assert all(response.closed for response in responses)
        if blob:
            assert (tmp_path / "layer").read_bytes() == layer[:5]


@pytest.mark.parametrize("wrapper", [lambda error: error,
    lambda error: aiohttp.ClientConnectorError(None, error),
    lambda error: aiohttp.ClientConnectorDNSError(None, error)])
@pytest.mark.parametrize("code,retry", [(socket.EAI_AGAIN, True), (socket.EAI_NONAME, False)])
async def test_dns_temporary_only_retry(wrapper, code, retry):
    error = wrapper(socket.gaierror(code, "dns"))
    assert retryable_transport(error) is retry
    session = Session([error, Response()])
    clock = Clock()
    budget = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rng=lambda: 0)
    if retry:
        assert await dl._bytes(session, "https://ghcr.io/token", budget=budget) == b"ok"
        assert len(session.calls) == 2 and clock.sleeps == [1]
    else:
        with pytest.raises(type(error)):
            await dl._bytes(session, "https://ghcr.io/token", budget=budget)
        assert len(session.calls) == 1 and not clock.sleeps


@pytest.mark.parametrize("code", [errno.EACCES, errno.ENOSPC, errno.EPIPE, errno.ECONNRESET])
async def test_local_blob_write_oserror_never_retries(code, tmp_path):
    pin, _, _, layer = artifact()
    session = Session([Response(layer)])
    class Output:
        def write(self, _):
            raise OSError(code, "local file, not the network")
        def close(self):
            pass
    class Destination:
        def open(self, _):
            return Output()
    clock = Clock()
    budget = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rng=lambda: 0)
    with pytest.raises(dl.ArtifactError, match="^artifact filesystem failure$"):
        await dl._blob(session, "https://ghcr.io/blob", pin, Destination(), token=None, budget=budget)
    assert len(session.calls) == 1 and not clock.sleeps and budget.retries == 0


async def test_default_active_read_after_days_cancel_message_and_drain():
    entered, cleaned = asyncio.Event(), asyncio.Event()
    clock = Clock()
    budget = ReadRetryBudgetAsync(clock=clock)
    class Stalled(Response):
        async def iter_chunked(self, _):
            clock.now = 14 * 86400
            entered.set()
            try:
                await asyncio.Event().wait()
                yield b"not reached"
            finally:
                cleaned.set()
    response = Stalled()
    observed = []
    caller = asyncio.create_task(observe_cancellation(dl._bytes(Session([response]), "https://ghcr.io/token", budget=budget), observed))
    await entered.wait()
    assert budget.remaining == math.inf and not caller.done()
    caller.cancel("user stopped long download")
    with pytest.raises(asyncio.CancelledError) as error:
        await caller
    assert caller.cancelled()
    assert_original_cancellation(observed, error.value, "user stopped long download")
    assert response.closed and cleaned.is_set() and budget.retries == 0


@pytest.mark.parametrize("timeout", [None, 120])
async def test_repeated_cancel_during_drain_preserves_first_cancel(timeout):
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    budget = ReadRetryBudgetAsync(timeout=timeout)
    children = []
    async def action(operation):
        children.append(asyncio.current_task())
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
            raise ValueError("secondary cleanup error")
    observed = []
    caller = asyncio.create_task(observe_cancellation(budget.run(action), observed))
    await entered.wait()
    caller.cancel("first user cancellation")
    await cleanup.wait()
    caller.cancel("second cancellation")
    release.set()
    with pytest.raises(asyncio.CancelledError) as error:
        await caller
    assert caller.cancelled()
    assert_original_cancellation(observed, error.value, "first user cancellation")
    assert children[0].done() and children[0]._log_traceback is False
    assert budget.retries == 0


@pytest.mark.parametrize("primary", [ValueError("primary body failure"), None])
async def test_blob_close_error_not_retryable_or_mask_primary(primary):
    pin, _, _, layer = artifact()
    session = Session([Response(layer, error=primary)])
    class Output:
        def write(self, _):
            pass
        def close(self):
            raise OSError(errno.EPIPE, "local close")
    class Destination:
        def open(self, _):
            return Output()
    clock = Clock()
    budget = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rng=lambda: 0)
    if primary is not None:
        with pytest.raises(ValueError) as error:
            await dl._blob(session, "https://ghcr.io/blob", pin, Destination(), token=None, budget=budget)
        assert error.value is primary
    else:
        with pytest.raises(dl.ArtifactError, match="^artifact filesystem failure$"):
            await dl._blob(session, "https://ghcr.io/blob", pin, Destination(), token=None, budget=budget)
    assert len(session.calls) == 1 and not clock.sleeps and budget.retries == 0
