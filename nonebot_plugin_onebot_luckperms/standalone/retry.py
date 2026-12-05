"""Attempt-bounded GET-only retries; optional deadlines are for explicit probes."""
from __future__ import annotations

import asyncio
import errno
import math
import random
import socket
import ssl
import time
from email.utils import parsedate_to_datetime

import aiohttp
import logging

if __package__:
    from ..faults import Fault
else:
    # Standalone upstream probe loads this file without importing NoneBot.
    import importlib.util
    from pathlib import Path
    import sys
    _name = "_oblp_standalone_faults"
    if _name not in sys.modules:
        _spec = importlib.util.spec_from_file_location(_name, Path(__file__).resolve().parents[1] / "faults.py")
        _module = importlib.util.module_from_spec(_spec)
        sys.modules[_name] = _module
        _spec.loader.exec_module(_module)
    Fault = sys.modules[_name].Fault

_LOG = logging.getLogger(__name__)
_RESOURCES = frozenset("startup service rest bridge editor artifact cache lease process output observer mirror release registry metadata".split())


def fault_for(error, phase, source):
    try:
        existing = getattr(error, "fault", None)
    except Exception:
        existing = None
    if isinstance(existing, Fault):
        return existing
    category = ("filesystem" if isinstance(error, OSError) and not isinstance(error, (TimeoutError, aiohttp.ClientError))
                else "transport" if isinstance(error, aiohttp.ClientError)
                else "unavailable" if isinstance(error, TimeoutError)
                else "internal")
    return Fault(category, phase, source)


def report_failure(error, phase, source, resource):
    if isinstance(error, asyncio.CancelledError):
        return None
    fault = fault_for(error, phase, source)
    if phase == "cleanup" and fault.phase not in ("cleanup", "close"):
        from dataclasses import replace
        fault = replace(fault, phase="cleanup")
    resource = resource if resource in _RESOURCES else "observer"
    try:
        _LOG.warning("OBLP fault category=%s phase=%s source=%s status=%s attempts=%s requests=%s resource=%s",
                     fault.category, fault.phase, fault.source, fault.status, fault.attempts, fault.requests, resource)
    except Exception:
        pass
    return fault


def cleanup_call(action, *, primary=None, source="artifact", resource="artifact", confirmed=False):
    try:
        return action()
    except BaseException as error:
        report_failure(error, "cleanup", source, resource)
        if isinstance(error, asyncio.CancelledError) and primary is None:
            raise
        if primary is None and not confirmed:
            raise


RETRY_STATUSES = frozenset({429, 502, 503, 504})


class ReadRetryExhausted(RuntimeError):
    """Static bounded reason; never contains transport exception text."""
    def __init__(self, reason, *, fault=None):
        super().__init__(reason)
        self.fault = fault


class PartialBodyError(aiohttp.ClientPayloadError):
    """A transport adapter may explicitly mark interrupted response bodies."""


def retryable_transport(error):
    # Never classify arbitrary filesystem OSError as a network failure.
    if isinstance(error, (aiohttp.ClientSSLError, ssl.SSLError)):
        return False
    reset_codes = {errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE}
    for module in (errno, socket):
        code = getattr(module, "WSAECONNRESET", None)
        if code is not None:
            reset_codes.add(code)
    if isinstance(error, socket.gaierror):
        return error.errno == socket.EAI_AGAIN
    dns_error = getattr(aiohttp, "ClientConnectorDNSError", ())
    if dns_error and isinstance(error, dns_error):
        return (isinstance(error.os_error, socket.gaierror)
                and error.os_error.errno == socket.EAI_AGAIN)
    if isinstance(error, aiohttp.ClientConnectorError):
        if isinstance(error.os_error, socket.gaierror):
            return error.os_error.errno == socket.EAI_AGAIN
        return error.os_error.errno in reset_codes | {
            errno.ECONNREFUSED, errno.ETIMEDOUT, errno.ENETUNREACH, errno.EHOSTUNREACH}
    reset_error = getattr(aiohttp, "ClientConnectionResetError", ())
    if reset_error and isinstance(error, reset_error):
        return True
    if isinstance(error, aiohttp.ClientOSError):
        return error.errno in reset_codes | {errno.ETIMEDOUT}
    if isinstance(error, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return True
    if isinstance(error, OSError) and error.errno in reset_codes:
        return True
    return isinstance(error, (aiohttp.ServerDisconnectedError,
                              aiohttp.ServerTimeoutError, aiohttp.ClientPayloadError))


class ReadRetryBudgetAsync:
    """One chain request budget; each byte/blob operation gets <=4 tries.

    Downloads have no deadline. Explicit probe timeouts retain a 120s ceiling.
    Equal jitter defaults to base 2s and cap 30s. Optional rate_limit_delays
    opt GET consumers into a 403/429 schedule, not a download deadline.
    Retry-After is never clipped; scheduled waits use max(schedule, Retry-After).
    Clock/sleep/rng are injectable.
    """
    def __init__(self, *, timeout=None, deadline=None, max_attempts=4,
                 max_requests=32, base=2.0, cap=30.0, jitter="equal",
                 clock=time.monotonic, wall_clock=time.time, sleep=asyncio.sleep,
                 rng=random.random, rate_limit_delays=None, deadline_cap=120.0):
        def numeric(value):
            try:
                return type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                return False
        if ((timeout is not None and (not numeric(timeout) or timeout <= 0))
                or type(max_attempts) is not int or not 1 <= max_attempts <= 4
                or type(max_requests) is not int or not 1 <= max_requests <= 32
                or not numeric(base) or base < 0 or not numeric(cap) or cap < 0
                or (deadline is not None and not numeric(deadline))
                or (deadline_cap is not None and (not numeric(deadline_cap) or not 0 < deadline_cap <= 600))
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
        self.deadline = deadline
        if timeout is not None:
            window = min(timeout, deadline_cap) if deadline_cap is not None else timeout
            self.deadline = min(now + window, deadline if deadline is not None else math.inf)
        self.max_attempts, self.max_requests = max_attempts, max_requests
        self.base, self.cap, self.jitter = base, cap, jitter
        self.rate_limit_delays = rate_limit_delays
        self.last_fault = None
        self.requests = self.retries = 0
        self.reasons = {}  # Fixed keys only, bounded by the request budget.

    @property
    def remaining(self):
        return math.inf if self.deadline is None else max(0.0, self.deadline - self.clock())

    @property
    def stats(self):
        return {"requests": self.requests, "retries": self.retries, "reasons": dict(self.reasons)}

    def request(self):
        if self.deadline is not None and not self.remaining:
            raise ReadRetryExhausted("read_deadline", fault=self.last_fault)
        if self.requests >= self.max_requests:
            raise ReadRetryExhausted("read_request_budget", fault=self.last_fault)
        self.requests += 1

    def operation(self):
        return _ReadOperation(self)

    async def run(self, action):
        operation = self.operation()
        while True:
            if self.deadline is not None and not self.remaining:
                raise ReadRetryExhausted("read_deadline", fault=self.last_fault)
            try:
                # Only explicit probes use the original absolute chain deadline.
                task = asyncio.create_task(action(operation))
                primary_error = None
                try:
                    if self.deadline is None:
                        await asyncio.wait({task})
                    else:
                        done, _ = await asyncio.wait({task}, timeout=self.remaining)
                        if task not in done:
                            raise ReadRetryExhausted("read_deadline", fault=self.last_fault)
                    result = task.result()
                    if self.deadline is not None and not self.remaining:
                        raise ReadRetryExhausted("read_deadline", fault=self.last_fault)
                    return result
                except BaseException as exc:
                    primary_error = exc
                    raise
                finally:
                    if not task.done():
                        task.cancel()
                    # Retrieve terminal errors without replacing caller cancellation
                    # or retrying a cleanup exception as a new network operation.
                    drain = asyncio.gather(task, return_exceptions=True)
                    cancelled_during_drain = None
                    while not drain.done():
                        try:
                            await asyncio.shield(drain)
                        except asyncio.CancelledError as exc:
                            if cancelled_during_drain is None:
                                cancelled_during_drain = exc
                    terminal = drain.result()[0]
                    if isinstance(terminal, BaseException) and terminal is not primary_error:
                        report_failure(terminal, "cleanup", "artifact", "observer")
                    if cancelled_during_drain is not None and primary_error is None:
                        raise cancelled_during_drain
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
        fault = Fault("http" if type(status) is int and 100 <= status <= 599 else "transport",
                      "download", "artifact", status=status if type(status) is int and 100 <= status <= 599 else None,
                      attempts=self.attempts, requests=budget.requests)
        budget.last_fault = fault
        if self.attempts >= budget.max_attempts:
            raise ReadRetryExhausted("read_attempt_budget", fault=fault)
        if budget.requests >= budget.max_requests:
            raise ReadRetryExhausted("read_request_budget", fault=fault)
        try:
            delay = budget.retry_after(retry_after)
        except ReadRetryExhausted as error:
            error.fault = fault
            raise
        scheduled = budget.rate_limit_delays is not None and type(status) is int and status in (403, 429)
        if scheduled:
            delay = max(budget.rate_limit_delays[self.attempts - 1], delay if delay is not None else 0)
        elif delay is None:
            ceiling = min(budget.cap, budget.base * 2 ** (self.attempts - 1))
            unit = budget.rng()
            if type(unit) not in (int, float) or not math.isfinite(unit):
                raise ReadRetryExhausted("read_invalid_jitter", fault=fault)
            unit = min(1.0, max(0.0, unit))
            delay = ceiling * (unit if budget.jitter == "full" else (1 + unit) / 2)
        if not math.isfinite(delay):
            reason = "read_deadline" if budget.deadline is not None else "read_retry_after_invalid"
            raise ReadRetryExhausted(reason, fault=fault)
        if budget.deadline is not None and delay >= budget.remaining:
            raise ReadRetryExhausted("read_deadline", fault=fault)
        key = "http_" + str(status) if type(status) is int and (status in RETRY_STATUSES or scheduled) else "transport"
        budget.reasons[key] = budget.reasons.get(key, 0) + 1
        budget.retries += 1
        self.attempts += 1
        await budget.sleep(delay)
        if budget.deadline is not None and not budget.remaining:
            raise ReadRetryExhausted("read_deadline", fault=fault)
