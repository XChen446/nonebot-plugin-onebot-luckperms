"""Bounded typed HTTP transport for the Java editor bridge.

Only the Java bridge talks to the official editor and applies changes. This
client does not evaluate permissions, trust signatures, or apply snapshots.
``partial`` and ``unknown`` are returned verbatim, never converted to success.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
import unicodedata
from email.utils import parsedate_to_datetime
from typing import Literal, Optional, TypedDict
from collections.abc import Iterable, Mapping
from urllib.parse import unquote, urlsplit
from uuid import UUID

import aiohttp
from yarl import URL

from ..backend.models import BackendError, ContextSet
from ..faults import Fault, OperationResult, BRIDGE_FAULT_CODES, BRIDGE_CODE_CATEGORIES
from dataclasses import replace
from functools import wraps

_MAX_BYTES = 2 * 1024 * 1024
_CODE = re.compile(r"[A-Za-z0-9]{1,128}\Z", re.ASCII)
_NONCE = re.compile(r"[0-9a-f]{4}-[0-9a-f]{4}\Z", re.ASCII)
_MAX_EVENTS = 256

# Legacy health had no profile and was verified only against LP 5.5.15.
# Profile-aware Java bridges report the actual LP version after their exact
# constructor/profile guard; Python checks the declaration, not the loaded Jar.
_HEALTH_CONTRACTS = {
    ("1", "manual_apply_code", "5.5.15", None),
    ("2", "trust_realtime", "5.5.15", None),
    ("1", "manual_apply_code", "5.5.15", "lp-5.5.15"),
    ("2", "trust_realtime", "5.5.15", "lp-5.5.15"),
    ("2", "trust_realtime", "5.5.93", "lp-5.5.93"),
}


class TrustResponse(TypedDict):
    sessionId: str
    status: Literal["trusted", "rejected", "partial", "unknown"]


class EditorEvent(TypedDict, total=False):
    type: Literal["trust_required", "connected", "applied", "rejected", "partial", "unknown", "closed", "followup_failed"]
    nonce: str
    browser: str
    newSessionId: str
    changes: int
    expiresAt: int


class EventsResponse(TypedDict):
    sessionId: str
    currentSessionId: str
    events: list[EditorEvent]
    expiresAt: int


def validate_events(data: object, session_id: str) -> EventsResponse:
    """Validate the bounded typed plane, never pass through remote components.

    Browser names are untrusted display hints: bounded, single-line and stripped
    of Unicode control/format characters (including bidi overrides).
    """
    try:
        if (not isinstance(data, dict) or set(data) - {"sessionId", "currentSessionId", "events", "expiresAt", "secondary"}
                or data.get("sessionId") != session_id):
            raise ValueError
        current = data["currentSessionId"]
        if not isinstance(current, str) or not _CODE.fullmatch(current):
            raise ValueError
        events = data["events"]
        if not isinstance(events, list) or len(events) > _MAX_EVENTS:
            raise ValueError
        expiry = data["expiresAt"]
        if type(expiry) is not int or not time.time() < expiry <= time.time() + 900:
            raise ValueError
        checked = []
        types = {"trust_required", "connected", "applied", "rejected", "partial", "unknown", "closed", "followup_failed"}
        for item in events:
            if (not isinstance(item, dict) or set(item) - {"type", "nonce", "browser", "newSessionId", "changes", "expiresAt", "fault", "secondary"}
                    or not isinstance(item.get("type"), str) or item["type"] not in types):
                raise ValueError
            event = dict(item)
            for field, grammar in (("nonce", _NONCE), ("newSessionId", _CODE)):
                if field in event and (not isinstance(event[field], str) or not grammar.fullmatch(event[field])):
                    raise ValueError
            if event["type"] == "trust_required" and "nonce" not in event:
                raise ValueError
            if "nonce" in event and event["type"] != "trust_required":
                raise ValueError
            if "newSessionId" in event and event["type"] != "applied":
                raise ValueError
            if "changes" in event and (type(event["changes"]) is not int or not 0 <= event["changes"] <= 2147483647):
                raise ValueError
            if "expiresAt" in event and (type(event["expiresAt"]) is not int
                    or not time.time() < event["expiresAt"] <= time.time() + 900
                    or event["expiresAt"] != expiry):
                raise ValueError
            if "browser" in event:
                browser = event["browser"]
                if not isinstance(browser, str) or len(browser) > 4096:
                    raise ValueError
                browser.encode("utf-8")
                event["browser"] = "".join(c for c in browser
                                          if not unicodedata.category(c).startswith("C")
                                          and unicodedata.category(c) not in {"Zl", "Zp"}
                                          and c not in "[]")[:160]
            if "fault" in event:
                if event["type"] in {"partial", "unknown"}:
                    _wire_fault(event["fault"], route="apply", allowed=_EVENT_CODES, phases=frozenset(("verify", "apply")))
                elif event["type"] == "rejected":
                    _wire_fault(event["fault"], route="apply", allowed=frozenset(("permission_denied", "argument_permission_denied")), phases=frozenset(("apply",)))
                else:
                    raise ValueError
            if "secondary" in event:
                if event["type"] == "followup_failed":
                    if not isinstance(event["secondary"], list) or len(event["secondary"]) > 8:
                        raise ValueError
                    for reason in event["secondary"]:
                        _wire_fault(reason, route="apply", allowed=_FOLLOWUP_CODES, phases=frozenset(("followup",)))
                elif event["type"] in {"partial", "unknown", "closed"}:
                    _secondary(event["secondary"], "events")
                else:
                    raise ValueError
            checked.append(event)
        if current != session_id:
            followups = [event for event in checked if event.get("newSessionId") == current]
            if not followups or followups[-1].get("expiresAt") != expiry:
                raise ValueError
        result = {"sessionId": session_id, "currentSessionId": current, "events": checked, "expiresAt": expiry}
        if "secondary" in data:
            _secondary(data["secondary"], "events")
            result["secondary"] = data["secondary"]
        return result
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise BridgeProtocolError("Invalid editor bridge events response") from None


class BridgeError(BackendError):
    """Bridge failure with a local, credential-free message."""


class BridgeHTTPError(BridgeError):
    def __init__(self, status: int, *, code: str | None = None, fault: Fault | None = None):
        self.status = status
        self.code = code if type(code) is str and code in BRIDGE_FAULT_CODES else None
        super().__init__(f"Editor bridge request failed (HTTP {status})", fault=fault or
                         Fault(BRIDGE_CODE_CATEGORIES[self.code] if self.code else "http",
                               "initialize", "bridge", status=status, code=self.code))
        self.result: OperationResult | None = None


class BridgeProtocolError(BridgeError):
    """The bridge response violated its wire contract."""
    def __init__(self, *args, fault: Fault | None = None):
        super().__init__(*args, fault=fault or Fault("protocol", "read", "bridge"))


def _text(value: object, label: str, *, limit: int = 4096) -> str:
    if (not isinstance(value, str) or not value or len(value) > limit
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError(f"Invalid {label}")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"Invalid {label}") from None
    return value


def _uuid(value: object) -> str:
    try:
        if not isinstance(value, str) or len(value) != 36 or str(UUID(value)) != value.lower():
            raise ValueError
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("owner/user must be a canonical UUID string") from None


def _base_url(value: str) -> str:
    try:
        _text(value, "bridge base URL")
        if any(c.isspace() for c in value) or "\\" in value or "?" in value or "#" in value:
            raise ValueError
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or (parts.port is not None and not 1 <= parts.port <= 65535)):
            raise ValueError
        # Do not accept ambiguous encoded authorities or multiply encoded paths.
        if "%" in parts.netloc or parts.netloc.endswith(":"):
            raise ValueError
        decoded = unquote(parts.path, errors="strict")
        if ("%" in decoded or "\\" in decoded or any(c.isspace() for c in decoded)
                or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
                or any(p in (".", "..") for p in decoded.split("/"))):
            raise ValueError
        url = URL(value)
        if not url.is_absolute() or not url.host:
            raise ValueError
        return str(url).rstrip("/")
    except (ValueError, TypeError, UnicodeError):
        raise ValueError("Invalid editor bridge base URL") from None


def _scope(value: object) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError("Invalid editor scope")
    kind = value.get("type")
    if not isinstance(kind, str) or kind not in ("global", "user", "group"):
        raise ValueError("Invalid editor scope")
    if kind == "global":
        if set(value) != {"type"}:
            raise ValueError("Invalid global editor scope")
        return {"type": kind}
    if set(value) != {"type", "id"}:
        raise ValueError("Invalid editor subject scope")
    identifier = _uuid(value["id"]) if kind == "user" else _text(value["id"], "group id", limit=36)
    if kind == "group" and (any(c.isspace() for c in identifier)
                            or identifier in (".", "..") or "/" in identifier or "\\" in identifier):
        raise ValueError("Invalid editor group id")
    return {"type": kind, "id": identifier}


def _object_pairs(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _constant(value: str) -> object:
    raise ValueError("non-finite JSON number")


def _float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("non-finite JSON number")
    return result


def _json_tree(value: object) -> None:
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _json_tree(item)
    elif isinstance(value, list):
        for item in value:
            _json_tree(item)


_ROUTE_PHASE = {"/health": "health", "/v1/editor/sessions": "open",
                "/v1/editor/apply": "apply", "/v1/editor/trust": "trust",
                "/v1/editor/events": "events"}
_WRITES = frozenset(("open", "apply", "trust"))
_RULES: dict[str, tuple[frozenset[int], dict[str, frozenset[str]], bool]] = {}

_MAX_RETRY_AFTER = 128
_RETRY_AFTER_SECONDS = re.compile(r"[0-9]{1,128}\Z", re.ASCII)


def _monotonic() -> float:
    """Single indirection so tests can drive the cooldown clock exactly."""
    return time.monotonic()


def _retry_after(value: object, *, now: float | None = None) -> float | None:
    """Standard ``Retry-After`` as a non-negative duration, or None if unusable.

    Delta-seconds and HTTP-date are both accepted. A missing or malformed value
    returns None so no caller can mistake an unknown wait for a real one or
    invent a duration; a legal long duration is preserved, never shortened.
    """
    if type(value) is not str:
        return None
    # Reject control characters outright rather than silently trimming them,
    # and keep an obs-fold or embedded newline from becoming a duration.
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    text = value.strip()
    if not text or len(text) > _MAX_RETRY_AFTER:
        return None
    if _RETRY_AFTER_SECONDS.fullmatch(text):
        try:
            seconds = float(text)
        except (ValueError, OverflowError):
            return None
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    try:
        moment = parsedate_to_datetime(text)
        if moment.tzinfo is None:
            return None
        seconds = moment.timestamp() - (time.time() if now is None else now)
    except (TypeError, ValueError, OverflowError, IndexError):
        return None
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _rules(codes, statuses, routes, *, uncertain=False):
    for code in codes.split():
        _RULES[code] = (frozenset(statuses), {route: frozenset(phases) for route, phases in routes.items()}, uncertain)


_all = {route: ("initialize",) for route in ("health", "open", "apply", "trust", "events")}
for _code, _status in (("unauthorized", 401), ("invalid_request", 400), ("body_too_large", 413),
                       ("method_not_allowed", 405), ("unsupported_media_type", 415), ("not_found", 404)):
    _rules(_code, (_status,), _all)
_rules("bridge_busy bridge_closed operation_cancelled", (503,), {r: ("initialize",) for r in ("open", "apply", "trust", "events")})
_rules("permission_denied argument_permission_denied", (403,), {r: (r,) for r in ("open", "apply", "trust", "events")})
for _code, _status in (("session_identity_mismatch", 403), ("unknown_session", 404), ("session_expired", 410), ("session_not_ready", 409)):
    _rules(_code, (_status,), {r: (r,) for r in ("apply", "trust", "events")})
_rules("proposal_session_mismatch scope_expansion protected_inheritance structural_edit_forbidden node_edit_unsupported trust_meta_tampered", (403,), {"apply": ("apply",)})
_rules("protected_group", (403,), {"open": ("open",), "apply": ("apply",)})
_rules("holder_not_found", (404,), {"open": ("open",)})
_rules("holder_limit", (413,), {"open": ("open",)})
_rules("official_session_unavailable", (409,), {"apply": ("apply",)})
_rules("invalid_nonce", (403,), {"trust": ("trust",)})
_rules("invalid_nonce_format", (400,), {"trust": ("trust",)})
_rules("stale_generation", (409,), {"events": ("events",)})
_rules("snapshot_conflict", (409,), {"apply": ("apply", "verify"), "trust": ("trust", "verify")}, uncertain=True)
_rules("holder_missing socket_unavailable", (409, 503), {"open": ("open",), "apply": ("apply", "verify"), "trust": ("trust", "verify")}, uncertain=True)
for _code, _status in (("trust_side_effect_conflict", 409), ("trust_readback_failed", 503), ("trust_rejected", 403)):
    _rules(_code, (_status,), {"trust": ("verify",)}, uncertain=True)
_rules("backend_not_ready backend_unavailable bytebin_unavailable engine_closed session_limit unsupported internal_version_incompatible incompatible_bytebin_key internal_failure", (503,), {"open": ("open",), "apply": ("apply", "verify"), "trust": ("trust", "verify"), "events": ("events",), "health": ("health",)}, uncertain=True)
_rules("operation_timeout", (504,), {r: (r,) for r in ("open", "apply", "trust", "events")}, uncertain=True)
# New Java code. A refused request was never sent, so only the explicit typed
# body (``rejected``/``writeAttempted:false``) may claim that; the legacy path
# stays unknown, and only the routes Java can actually answer are accepted.
_rules("rate_limited", (429,), {"open": ("open",), "apply": ("apply", "verify"),
                                "trust": ("trust", "verify"), "events": ("events",)})
del _all, _code, _status

_CLEANUP_CODES = frozenset(("internal_failure", "backend_unavailable"))
_FOLLOWUP_CODES = frozenset("permission_denied argument_permission_denied bytebin_unavailable session_limit engine_closed backend_unavailable internal_failure internal_version_incompatible rate_limited".split())
_EVENT_CODES = frozenset("backend_unavailable internal_failure internal_version_incompatible snapshot_conflict holder_missing rate_limited".split())
# A 503 may only park a cooldown when the server says it is a service-unavailable
# pause; every other 503 keeps its own meaning and never becomes a rate limit.
_SERVICE_UNAVAILABLE = frozenset("service_unavailable backend_unavailable backend_not_ready engine_closed internal_failure".split())


def _retry_after_wire(value: object) -> float:
    """Optional typed cooldown: a strict non-negative finite integer."""
    if type(value) is not int or type(value) is bool or not 0 <= value <= 2147483647:
        raise ValueError
    return float(value)


def _wire_fault(value: object, *, route: str, status: int | None = None,
                allowed: frozenset[str] | None = None, phases: frozenset[str] | None = None) -> Fault:
    if not isinstance(value, dict) or set(value) - {"retryAfterSeconds"} != {"code", "phase"}:
        raise ValueError
    code, phase = value["code"], value["phase"]
    if type(code) is not str or code not in BRIDGE_FAULT_CODES or type(phase) is not str:
        raise ValueError
    retry_after = _retry_after_wire(value["retryAfterSeconds"]) if "retryAfterSeconds" in value else None
    if allowed is not None:
        if code not in allowed or phase not in phases:
            raise ValueError
    else:
        statuses, routes, _ = _RULES[code]
        if route not in routes or phase not in routes[route] or (status is not None and status not in statuses):
            raise ValueError
    return Fault(BRIDGE_CODE_CATEGORIES[code], phase, "bridge", status=status, code=code,
                 retry_after=retry_after)


def _warnings_invalid(data: dict) -> bool:
    """Concurrency notices are advisory text only; they never carry decisions."""
    if "warnings" not in data:
        return False
    value = data["warnings"]
    return (not isinstance(value, list) or len(value) > 16
            or any(type(item) is not str or not 0 < len(item) <= 128 for item in value))


def _secondary(value: object, route: str, *, followup: bool = False) -> tuple[Fault, ...]:
    if not isinstance(value, list) or len(value) > 8:
        raise ValueError
    checked = []
    for item in value:
        if followup and isinstance(item, dict) and item.get("phase") == "followup":
            checked.append(_wire_fault(item, route=route, allowed=_FOLLOWUP_CODES, phases=frozenset(("followup",))))
        else:
            checked.append(_wire_fault(item, route=route, allowed=_CLEANUP_CODES, phases=frozenset(("cleanup", "close"))))
    return tuple(checked)


def _legacy_rejected(code: str, status: int, route: str) -> bool:
    statuses, routes, uncertain = _RULES[code]
    if status not in statuses or route not in routes:
        return False
    if uncertain:
        return route == "trust" and code == "socket_unavailable" and status == 409
    if code == "argument_permission_denied" and route == "trust":
        return False
    # A sent POST that came back 429 proves no outcome: an old-style body has no
    # write boundary, so it may never be projected as a refusal.
    if code == "rate_limited":
        return False
    return route in _WRITES


def _http_error(status: int, data: object, route: str, header_retry_after: float | None = None) -> BridgeHTTPError:
    write = route in _WRITES
    fallback = Fault("protocol", route, "bridge", status=status)
    outcome, attempted, fault, secondary = ("unknown" if write else "not_started"), write, fallback, ()
    try:
        if not isinstance(data, dict) or set(data) - {"status", "error", "outcome", "writeAttempted", "secondary"} or data.get("status") != "rejected":
            raise ValueError
        error = data["error"]
        new = bool(set(data) & {"outcome", "writeAttempted", "secondary"})
        if not isinstance(error, dict) or set(error) - {"code", "message", "phase", "retryAfterSeconds"} or "code" not in error:
            raise ValueError
        if "message" in error and type(error["message"]) is not str:
            raise ValueError
        if new != ("phase" in error) or (new and not {"outcome", "writeAttempted"}.issubset(data)):
            raise ValueError
        code = error["code"]
        if type(code) is not str or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code, re.ASCII):
            raise ValueError
        if code not in BRIDGE_FAULT_CODES:
            fault = Fault("http", route, "bridge", status=status)
        else:
            statuses, routes, uncertain = _RULES[code]
            if status not in statuses or route not in routes:
                raise ValueError
            phase = error.get("phase", next(iter(routes[route] - {"verify"}), "verify"))
            wire = {"code": code, "phase": phase}
            if "retryAfterSeconds" in error:
                wire["retryAfterSeconds"] = error["retryAfterSeconds"]
            fault = _wire_fault(wire, route=route, status=status)
            # A plain 503 keeps its own meaning; only an explicit
            # service-unavailable code may publish a header cooldown.
            parked = header_retry_after if status == 429 or code in _SERVICE_UNAVAILABLE else None
            delays = [delay for delay in (fault.retry_after, parked) if delay is not None]
            fault = replace(fault, retry_after=max(delays) if delays else None)
            if new:
                attempted = data["writeAttempted"]
                outcome = data["outcome"]
                if type(attempted) is not bool or type(outcome) is not str:
                    raise ValueError
                # Only a documented refusal keeps "no request was sent"; a
                # refused-after-write code can never prove that.
                refuses = code == "rate_limited" and status == 429
                if not write:
                    valid = outcome == "not_started" and not attempted
                elif code == "operation_timeout" or phase == "verify":
                    valid = outcome == "unknown" and attempted
                elif uncertain:
                    valid = (outcome, attempted) in (("rejected", False), ("unknown", True))
                elif refuses:
                    valid = (outcome, attempted) in (("rejected", False), ("unknown", True))
                else:
                    valid = outcome == "rejected" and not attempted
                if not valid:
                    raise ValueError
                secondary = _secondary(data.get("secondary", []), route, followup=route == "apply")
            elif _legacy_rejected(code, status, route):
                outcome, attempted = "rejected", False
    except (ValueError, KeyError, TypeError):
        outcome, attempted, fault, secondary = ("unknown" if write else "not_started"), write, fallback, ()
        # A header may park the next request and a matching 429 is a rate limit,
        # but neither rewrites the rejected body: an unparsable error stays an
        # unproven outcome, and no arbitrary remote code is published.
        if header_retry_after is not None and status == 429:
            fault = replace(fault, retry_after=header_retry_after)
        if status == 429 and route in _RULES["rate_limited"][1]:
            fault = replace(fault, category=BRIDGE_CODE_CATEGORIES["rate_limited"], code="rate_limited")
    caught = BridgeHTTPError(status, code=fault.code, fault=fault)
    caught.result = OperationResult(outcome, attempted, fault=fault, secondary=secondary)
    return caught


def bridge_operation_result(data: dict, route: str) -> OperationResult:
    """Requires a response validated and request-bound by the client."""
    new = bool(set(data) & {"outcome", "writeAttempted", "fault", "secondary"})
    if new and not {"outcome", "writeAttempted"}.issubset(data):
        raise ValueError
    status = data.get("status")
    outcome = "completed" if route == "open" or status in ("applied", "no_changes", "trusted") else "partial" if status == "partial" else "unknown"
    attempted = True
    if new:
        if type(data["writeAttempted"]) is not bool or type(data["outcome"]) is not str:
            raise ValueError
        expected = ("rejected", False) if route == "trust" and status == "rejected" else (outcome, True)
        if (data["outcome"], data["writeAttempted"]) != expected:
            raise ValueError
        outcome, attempted = expected
    fault = None
    if "fault" in data:
        if outcome not in ("partial", "unknown"):
            raise ValueError
        fault = _wire_fault(data["fault"], route=route)
        primary_codes = frozenset("snapshot_conflict holder_missing socket_unavailable trust_side_effect_conflict trust_readback_failed trust_rejected backend_not_ready backend_unavailable bytebin_unavailable engine_closed session_limit unsupported internal_version_incompatible incompatible_bytebin_key internal_failure operation_timeout rate_limited".split())
        if (fault.code not in primary_codes or fault.phase not in ("apply", "trust", "verify")
                or (fault.code in {"snapshot_conflict", "holder_missing", "socket_unavailable"} and fault.phase != "verify")
                or (fault.code == "rate_limited" and (route not in ("apply", "trust") or fault.phase not in ("apply", "trust", "verify")))
                or (fault.code == "operation_timeout" and (route != "apply" or outcome != "unknown"))):
            raise ValueError
    elif outcome in ("partial", "unknown"):
        if new:
            raise ValueError
        fault = Fault("unavailable", route, "bridge")
    secondary = _secondary(data.get("secondary", []), route, followup=route == "apply")
    return OperationResult(outcome, attempted, (route,) if outcome == "completed" else (), fault, secondary)


class EditorBridgeClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 20):
        self._base_url = _base_url(base_url)
        _text(api_key, "bridge API key")
        if not api_key.isascii() or any(c.isspace() for c in api_key):
            raise ValueError("Invalid bridge API key")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be a positive finite number")
        self._api_key = api_key
        self._timeout = aiohttp.ClientTimeout(total=float(timeout))
        self._session: aiohttp.ClientSession | None = None
        self._closed = False
        self._contract: tuple[str, str] | None = None
        # Instance-wide monotonic deadline. The server's cooldown is shared by
        # every route, so the next request is refused locally instead of sent.
        # Deliberately not a module global: instances never leak state to each
        # other, and start/close never clears what the server already told us.
        self._not_before: float = 0.0

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=self._timeout, trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                connector=aiohttp.TCPConnector(force_close=True),
            )
        self._closed = False

    async def close(self) -> None:
        self._closed = True
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    def _cooldown_remaining(self) -> float:
        """Seconds left on the known server cooldown; 0 when a call may go out."""
        try:
            remaining = self._not_before - _monotonic()
        except (TypeError, ValueError):
            return 0.0
        return remaining if isinstance(remaining, float) and math.isfinite(remaining) and remaining > 0 else 0.0

    def _note_retry_after(self, seconds: float | None) -> None:
        """Extend, never shorten, the local deadline from a controlled hint."""
        if seconds is None or type(seconds) is bool or not isinstance(seconds, (int, float)):
            return
        if not math.isfinite(seconds) or seconds <= 0:
            return
        deadline = _monotonic() + float(seconds)
        if math.isfinite(deadline) and deadline > self._not_before:
            self._not_before = deadline

    def _note_result_cooldown(self, result: OperationResult) -> None:
        for fault in (result.fault, *result.secondary):
            if fault is not None and fault.code == "rate_limited":
                self._note_retry_after(fault.retry_after)

    def _local_rate_limit(self, path: str) -> BridgeError:
        """Refuse a parked write without dispatch, replay or holding a lock.

        Safety still outranks speed: the write is only ``rejected`` because the
        gate provably stopped it before any HTTP was attempted.
        """
        route = _ROUTE_PHASE[path]
        seconds = self._cooldown_remaining()
        wait = int(math.ceil(seconds)) if seconds > 0 else 0
        fault = Fault("unavailable", route, "bridge", code="rate_limited", retry_after=float(wait))
        caught = BridgeHTTPError(429, code="rate_limited", fault=fault)
        caught.result = (OperationResult("rejected", False, fault=fault) if route in _WRITES
                         else OperationResult("not_started", False, fault=fault))
        return caught

    async def _request(self, method: str, path: str, payload: dict | None = None,
                       statuses: tuple[int, ...] = (200,)) -> dict:
        if self._closed:
            raise BridgeError("Editor bridge client is closed; call start explicitly to reopen", fault=Fault("unavailable", "initialize", "bridge"))
        # A known server cooldown parks the next *write*: no HTTP, no implicit
        # wait under a caller's lock, and no automatic replay. Read-only probes
        # (health) keep working so an operator can still see bridge state.
        if _ROUTE_PHASE[path] in _WRITES and self._cooldown_remaining():
            raise self._local_rate_limit(path)
        body = None
        if payload is not None:
            try:
                body = json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8")
                if len(body) > _MAX_BYTES:
                    raise ValueError
            except (ValueError, TypeError, UnicodeError, RecursionError):
                raise ValueError("Invalid or oversized editor bridge request") from None
        await self.start()
        session = self._session
        if session is None or session.closed:
            raise BridgeError("Editor bridge client is closed", fault=Fault("unavailable", "initialize", "bridge"))
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self._api_key}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            # All writes are POST (non-idempotent in aiohttp); never retry them.
            # force_close also prevents replay on a stale pooled connection.
            async with session.request(method, self._base_url + path, data=body,
                                       headers=headers, allow_redirects=False) as response:
                if response.status not in statuses:
                    # Captured before the body is judged: a documented cooldown
                    # must survive a malformed or unparsable error payload.
                    header_retry_after = (_retry_after(response.headers.get("Retry-After"))
                                          if response.status in (429, 503) else None)
                    error_data = None
                    try:
                        if response.content_type == "application/json" and (response.content_length is None or response.content_length <= _MAX_BYTES):
                            error_chunks = bytearray()
                            async for chunk in response.content.iter_chunked(65536):
                                error_chunks.extend(chunk)
                                if len(error_chunks) > _MAX_BYTES:
                                    raise ValueError
                            error_data = json.loads(error_chunks.decode("utf-8"), object_pairs_hook=_object_pairs,
                                                    parse_constant=_constant, parse_float=_float)
                            _json_tree(error_data)
                    except (ValueError, UnicodeError, RecursionError, aiohttp.ClientError, asyncio.TimeoutError, OSError):
                        pass
                    caught = _http_error(response.status, error_data, _ROUTE_PHASE[path], header_retry_after)
                    # Only a real cooldown parks later calls; no outcome is
                    # rewritten here, an unproven error stays unproven.
                    if response.status == 429 or caught.fault.code in ("rate_limited", *_SERVICE_UNAVAILABLE):
                        self._note_retry_after(caught.fault.retry_after)
                    raise caught
                if response.content_type != "application/json":
                    raise BridgeProtocolError("Expected editor bridge JSON content type")
                if response.content_length is not None and response.content_length > _MAX_BYTES:
                    raise BridgeProtocolError("Editor bridge response exceeds size limit")
                chunks = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    chunks.extend(chunk)
                    if len(chunks) > _MAX_BYTES:
                        raise BridgeProtocolError("Editor bridge response exceeds size limit")
                try:
                    data = json.loads(chunks.decode("utf-8"), object_pairs_hook=_object_pairs,
                                      parse_constant=_constant, parse_float=_float)
                    _json_tree(data)
                    if not isinstance(data, dict):
                        raise ValueError
                except (ValueError, UnicodeError, RecursionError):
                    raise BridgeProtocolError("Invalid editor bridge JSON response") from None
                return data
        except BridgeError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            route = _ROUTE_PHASE[path]
            fault = Fault("transport", route, "bridge")
            caught = BridgeError("Editor bridge transport failed; write outcome may be unknown" if route in _WRITES
                                 else "Editor bridge transport failed", fault=fault)
            caught.result = OperationResult("unknown" if route in _WRITES else "not_started", route in _WRITES, fault=fault)
            raise caught from None

    async def health(self) -> dict:
        data = await self._request("GET", "/health")
        version, mode = data.get("version"), data.get("mode")
        lp_version, profile = data.get("luckPermsVersion"), data.get("profile")
        if (set(data) - {"healthy", "version", "mode", "luckPermsVersion", "profile"}
                or type(data.get("healthy")) is not bool or type(version) is not str or type(mode) is not str
                or type(lp_version) is not str
                or ("profile" in data and type(profile) is not str)
                or (version, mode, lp_version, profile) not in _HEALTH_CONTRACTS):
            raise BridgeProtocolError("Unsupported or invalid editor bridge health response")
        self._contract = (version, mode)
        return data

    @staticmethod
    def _binding(owner: str, bot_id: str, contexts: ContextSet) -> dict:
        if not isinstance(contexts, ContextSet):
            raise ValueError("contexts must be ContextSet")
        return {"owner": _uuid(owner), "botId": _text(bot_id, "bot id"), "contexts": contexts.to_pairs()}

    async def create_session(self, owner: str, bot_id: str, contexts: ContextSet,
                             scope: Mapping, known_permissions: Iterable[str] = (), *,
                             realtime: bool | None = None,
                             context_hints: Mapping[str, Iterable[str]] | None = None,
                             members: Iterable[Mapping] = ()) -> dict:
        """Create a session; None preserves the server's default mode."""
        if realtime is not None and type(realtime) is not bool:
            raise ValueError("realtime must be bool or None")
        payload = self._binding(owner, bot_id, contexts)
        expected_scope = _scope(scope)
        if isinstance(known_permissions, (str, bytes, Mapping)):
            raise ValueError("known_permissions must be a collection of strings")
        permissions = [_text(permission, "known permission") for permission in known_permissions]
        payload.update(scope=expected_scope, knownPermissions=permissions)
        if context_hints:
            # Candidates for the page's context picker. Hints only: the bridge
            # validates them and the official payload stays authoritative.
            if isinstance(context_hints, (str, bytes)) or not isinstance(context_hints, Mapping):
                raise ValueError("context_hints must map keys to value collections")
            hints = {}
            for key, values in context_hints.items():
                if isinstance(values, (str, bytes, Mapping)):
                    raise ValueError("context hint values must be a collection of strings")
                cleaned = [_text(value, "context hint value", limit=128) for value in values]
                if cleaned:
                    hints[_text(key, "context hint key", limit=32)] = cleaned
            if hints:
                payload["contextHints"] = hints
        if members:
            # Display entries only. The bridge loads each one with the name as a
            # hint, so a member who was never registered still shows a readable
            # label instead of a bare subject UUID, and nothing is written.
            entries = []
            for member in members:
                if not isinstance(member, Mapping):
                    raise ValueError("members must be mappings")
                entries.append({"id": _text(member["id"], "member id", limit=64),
                                "name": _text(member["name"], "member name", limit=16)})
            if entries:
                payload["members"] = entries
        if realtime is not None:
            payload["realtime"] = realtime
        data = await self._request("POST", "/v1/editor/sessions", payload, statuses=(200, 201))
        try:
            if set(data) - {"sessionId", "url", "expiresAt", "scope", "snapshot", "realtime", "outcome", "writeAttempted", "secondary"}:
                raise ValueError
            bridge_operation_result(data, "open")
            session_id = _text(data["sessionId"], "session id", limit=128)
            if not _CODE.fullmatch(session_id) or data["url"] != "https://luckperms.net/editor/" + session_id:
                raise ValueError
            expiry = data["expiresAt"]
            if type(expiry) is not int or not time.time() < expiry <= 253402300799:
                raise ValueError
            if _scope(data["scope"]) != expected_scope:
                raise ValueError
            if "snapshot" in data and not isinstance(data["snapshot"], dict):
                raise ValueError
            if "realtime" in data and type(data["realtime"]) is not bool:
                raise ValueError
            if realtime is not None and data.get("realtime") is not realtime:
                raise ValueError
            if self._contract == ("2", "trust_realtime") and "realtime" not in data:
                raise ValueError
            if self._contract == ("1", "manual_apply_code") and data.get("realtime", False):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise BridgeProtocolError("Invalid editor bridge session response") from None
        return data

    async def trust(self, session_id: str, nonce: str, owner: str,
                    bot_id: str, contexts: ContextSet) -> TrustResponse:
        payload = self._binding(owner, bot_id, contexts)
        if (not isinstance(session_id, str) or not _CODE.fullmatch(session_id)
                or not isinstance(nonce, str) or not _NONCE.fullmatch(nonce)):
            raise ValueError("Invalid editor session id or trust nonce")
        payload.update(sessionId=session_id, nonce=nonce)
        data = await self._request("POST", "/v1/editor/trust", payload)
        try:
            if (set(data) - {"sessionId", "status", "outcome", "writeAttempted", "fault", "secondary", "warnings"}
                    or _warnings_invalid(data)
                    or data.get("sessionId") != session_id or type(data.get("status")) is not str
                    or data["status"] not in {"trusted", "rejected", "partial", "unknown"}
                    or (data["status"] in {"partial", "unknown"} and "outcome" not in data)):
                raise ValueError
            result = bridge_operation_result(data, "trust")
        except (ValueError, TypeError, KeyError):
            raise BridgeProtocolError("Invalid editor bridge trust response") from None
        self._note_result_cooldown(result)
        return data

    async def events(self, session_id: str, owner: str,
                     bot_id: str, contexts: ContextSet) -> EventsResponse:
        payload = self._binding(owner, bot_id, contexts)
        if not isinstance(session_id, str) or not _CODE.fullmatch(session_id):
            raise ValueError("Invalid editor session id")
        payload.update(sessionId=session_id)
        data = validate_events(await self._request("POST", "/v1/editor/events", payload), session_id)
        for item in data["events"]:
            for fault in ([item["fault"]] if "fault" in item else []) + item.get("secondary", []):
                if fault["code"] == "rate_limited":
                    self._note_retry_after(_retry_after_wire(fault["retryAfterSeconds"]) if "retryAfterSeconds" in fault else None)
        return data

    async def apply(self, session_id: Optional[str], code: str, owner: str,
                    bot_id: str, contexts: ContextSet, *, force: bool = False) -> dict:
        payload = self._binding(owner, bot_id, contexts)
        _text(code, "editor apply code", limit=128)
        if not _CODE.fullmatch(code):
            raise ValueError("Invalid editor apply code")
        if force:
            # Escape hatch: the code is self-contained, so no session id is sent.
            payload.update(code=code, force=True)
        else:
            _text(session_id, "session id", limit=128)
            if not _CODE.fullmatch(session_id):
                raise ValueError("Invalid editor session id or apply code")
            payload.update(sessionId=session_id, code=code)
        data = await self._request("POST", "/v1/editor/apply", payload)
        try:
            new = bool(set(data) & {"outcome", "writeAttempted", "fault", "secondary"})
            # Old bridges may omit the ID. New result fields are accepted only
            # with a strict ID bound to this request, before projecting outcomes.
            if new and (type(data.get("sessionId")) is not str
                        or not _CODE.fullmatch(data["sessionId"])
                        or (not force and data["sessionId"] != session_id)):
                raise ValueError
            if (set(data) - {"sessionId", "status", "changes", "retryable", "newSessionId", "expiresAt", "followupFailed", "outcome", "writeAttempted", "fault", "secondary", "warnings"}
                    or _warnings_invalid(data)
                    or type(data.get("status")) is not str
                    or data["status"] not in ("applied", "no_changes", "partial", "unknown")
                    or ("changes" in data and (type(data["changes"]) is not int or not 0 <= data["changes"] <= 2147483647))
                    or (not force and "sessionId" in data and data["sessionId"] != session_id)
                    or ("retryable" in data and data["retryable"] is not False)
                    or (("newSessionId" in data) != ("expiresAt" in data))):
                raise ValueError
            result = bridge_operation_result(data, "apply")
            if "newSessionId" in data:
                if (result.outcome != "completed" or type(data["newSessionId"]) is not str
                        or not _CODE.fullmatch(data["newSessionId"]) or data["newSessionId"] == session_id
                        or type(data["expiresAt"]) is not int or not time.time() < data["expiresAt"] <= time.time() + 900):
                    raise ValueError
            if "followupFailed" in data and (data["followupFailed"] is not True or result.outcome != "completed"):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise BridgeProtocolError("Invalid editor bridge apply response") from None
        self._note_result_cooldown(result)
        return data


def _bridge_phase(function, phase):
    @wraps(function)
    async def run(*args, **kwargs):
        try:
            return await function(*args, **kwargs)
        except BridgeError as error:
            if error.fault is None:
                error.fault = Fault("unavailable", phase, "bridge")
            elif error.fault.phase == "read":
                error.fault = replace(error.fault, phase=phase)
            if getattr(error, "result", None) is None:
                attempted = phase in _WRITES and error.fault.phase != "initialize"
                error.result = OperationResult("unknown" if attempted else "not_started",
                                               attempted, fault=error.fault)
            raise
    return run


for _operation, _phase in (("health", "health"), ("create_session", "open"),
                           ("apply", "apply"), ("trust", "trust"), ("events", "events")):
    setattr(EditorBridgeClient, _operation, _bridge_phase(getattr(EditorBridgeClient, _operation), _phase))
del _operation, _phase
