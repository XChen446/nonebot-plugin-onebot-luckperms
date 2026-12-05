"""Bounded GET-only retry policy; no plugin imports, URLs or credentials in stats."""
from __future__ import annotations

import asyncio
import errno
import math
import random
import socket
import time
from email.utils import parsedate_to_datetime

import aiohttp

RETRY_STATUSES = frozenset({429, 502, 503, 504})


class ReadRetryExhausted(RuntimeError):
    """Static bounded reason; never contains transport exception text."""


class PartialBodyError(aiohttp.ClientPayloadError):
    """A transport adapter may explicitly mark interrupted response bodies."""


def retryable_transport(error):
    # Unknown errors and DNS/certificate/security failures are permanent. In
    # particular, never treat arbitrary filesystem OSError as network failure.
    dns_error = getattr(aiohttp, "ClientConnectorDNSError", ())
    if isinstance(error, aiohttp.ClientSSLError) or (dns_error and isinstance(error, dns_error)):
        return False
    if isinstance(error, aiohttp.ClientConnectorError):
        if isinstance(error.os_error, socket.gaierror):
            return False
        return error.os_error.errno in {errno.ECONNREFUSED, errno.ECONNRESET,
                                       errno.ETIMEDOUT, errno.ENETUNREACH, errno.EHOSTUNREACH}
    reset_error = getattr(aiohttp, "ClientConnectionResetError", ())
    if reset_error and isinstance(error, reset_error):
        return True
    if isinstance(error, aiohttp.ClientOSError):
        return error.errno in {errno.ECONNRESET, errno.EPIPE, errno.ETIMEDOUT}
    return isinstance(error, (aiohttp.ServerDisconnectedError,
                              aiohttp.ServerTimeoutError, aiohttp.ClientPayloadError))


class ReadRetryBudgetAsync:
    """One chain deadline/request budget; each byte/blob operation gets <=4 tries.

    Equal jitter defaults to base 2s, cap 30s and a 120s deadline ceiling.
    Optional rate_limit_delays/deadline_cap opt GET consumers into a bounded
    403/429 schedule without altering generic retry statuses or OCI/Probe policy.
    Retry-After is never clipped; scheduled waits use max(schedule, Retry-After).
    Clock/sleep/rng are injectable.
    """
    def __init__(self, *, timeout=120.0, deadline=None, max_attempts=4,
                 max_requests=32, base=2.0, cap=30.0, jitter="equal",
                 clock=time.monotonic, wall_clock=time.time, sleep=asyncio.sleep,
                 rng=random.random, rate_limit_delays=None, deadline_cap=120.0):
        def numeric(value):
            try:
                return type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                return False
        if (not numeric(timeout) or timeout <= 0
                or type(max_attempts) is not int or not 1 <= max_attempts <= 4
                or type(max_requests) is not int or not 1 <= max_requests <= 32
                or not numeric(base) or base < 0 or not numeric(cap) or cap < 0
                or (deadline is not None and not numeric(deadline))
                or not numeric(deadline_cap) or not 0 < deadline_cap <= 600
                or type(jitter) is not str or jitter not in {"equal", "full"}
                or (rate_limit_delays is not None and
                    (type(rate_limit_delays) is not tuple or len(rate_limit_delays) != 3
                     or any(type(delay) is not int or not 0 < delay <= 600
                            for delay in rate_limit_delays)))):
            raise ValueError("invalid read retry policy")
        self.clock, self.wall_clock, self.sleep, self.rng = clock, wall_clock, sleep, rng
        now = clock()
        if not numeric(now):
            raise ValueError("invalid read retry policy")
        self.deadline = min(now + min(timeout, deadline_cap), deadline if deadline is not None else math.inf)
        self.max_attempts, self.max_requests = max_attempts, max_requests
        self.base, self.cap, self.jitter = base, cap, jitter
        self.rate_limit_delays = rate_limit_delays
        self.requests = self.retries = 0
        self.reasons = {}  # Fixed keys only, bounded by the request budget.

    @property
    def remaining(self):
        return max(0.0, self.deadline - self.clock())

    @property
    def stats(self):
        return {"requests": self.requests, "retries": self.retries, "reasons": dict(self.reasons)}

    def request(self):
        if not self.remaining:
            raise ReadRetryExhausted("read_deadline")
        if self.requests >= self.max_requests:
            raise ReadRetryExhausted("read_request_budget")
        self.requests += 1

    def operation(self):
        return _ReadOperation(self)

    async def run(self, action):
        operation = self.operation()
        while True:
            if not self.remaining:
                raise ReadRetryExhausted("read_deadline")
            try:
                # This is the original absolute chain deadline, not a fresh one.
                task = asyncio.create_task(action(operation))
                try:
                    done, _ = await asyncio.wait({task}, timeout=self.remaining)
                    if task not in done:
                        raise ReadRetryExhausted("read_deadline")
                    result = task.result()
                    if not self.remaining:
                        raise ReadRetryExhausted("read_deadline")
                    return result
                finally:
                    if not task.done():
                        task.cancel()
                    # Retrieve terminal errors without replacing caller cancellation
                    # or retrying a cleanup exception as a new network operation.
                    drain = asyncio.gather(task, return_exceptions=True)
                    cancelled_during_drain = False
                    while not drain.done():
                        try:
                            await asyncio.shield(drain)
                        except asyncio.CancelledError:
                            cancelled_during_drain = True
                    drain.result()
                    if cancelled_during_drain:
                        raise asyncio.CancelledError
            except Exception as error:
                if not retryable_transport(error):
                    raise
                await operation.retry(reason="transport")

    def retry_after(self, value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise ReadRetryExhausted("read_retry_after_invalid")
        value = value.strip()
        if value.isascii() and value.isdigit():
            return float(value) if len(value) <= 128 else math.inf
        if len(value) > 128:
            raise ReadRetryExhausted("read_retry_after_invalid")
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                raise ValueError
            return max(0.0, date.timestamp() - self.wall_clock())
        except (TypeError, ValueError, OverflowError):
            raise ReadRetryExhausted("read_retry_after_invalid") from None


class _ReadOperation:
    def __init__(self, budget):
        self.budget, self.attempts = budget, 1
        self.authorization_stripped = False

    async def retry(self, *, reason="transport", status=None, retry_after=None):
        budget = self.budget
        if self.attempts >= budget.max_attempts:
            raise ReadRetryExhausted("read_attempt_budget")
        if budget.requests >= budget.max_requests:
            raise ReadRetryExhausted("read_request_budget")
        delay = budget.retry_after(retry_after)
        scheduled = budget.rate_limit_delays is not None and type(status) is int and status in (403, 429)
        if scheduled:
            delay = max(budget.rate_limit_delays[self.attempts - 1], delay if delay is not None else 0)
        elif delay is None:
            ceiling = min(budget.cap, budget.base * 2 ** (self.attempts - 1))
            unit = budget.rng()
            if type(unit) not in (int, float) or not math.isfinite(unit):
                raise ReadRetryExhausted("read_invalid_jitter")
            unit = min(1.0, max(0.0, unit))
            delay = ceiling * (unit if budget.jitter == "full" else (1 + unit) / 2)
        if not math.isfinite(delay) or delay >= budget.remaining:
            raise ReadRetryExhausted("read_deadline")
        key = "http_" + str(status) if type(status) is int and (status in RETRY_STATUSES or scheduled) else "transport"
        budget.reasons[key] = budget.reasons.get(key, 0) + 1
        budget.retries += 1
        self.attempts += 1
        await budget.sleep(delay)
        if not budget.remaining:
            raise ReadRetryExhausted("read_deadline")
