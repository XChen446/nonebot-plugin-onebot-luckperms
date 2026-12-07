"""Small immutable diagnostic snapshots, independent of transports and NoneBot.

Only controlled tokens belong here. Never attach exceptions, remote text, URLs,
identities or credentials. A fault describes a failure, not proof of a write.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

CATEGORIES = frozenset("not_initialized identity context transport backend_auth authorization http protocol internal arguments configuration filesystem integrity compatibility unavailable".split())
SOURCES = frozenset("adapter rest bridge command bootstrap artifact java message lifecycle".split())
PHASES = frozenset("initialize identity context permission_check read preread write remove add open trust apply verify events followup download validate cache java_probe spawn health send message_load close cleanup".split())
OUTCOMES = frozenset(("not_started", "rejected", "completed", "partial", "unknown"))

# Local-only diagnostic reasons. Distinct from `code`, which is the wire vocabulary
# of the bridge protocol with strict route/HTTP pairings. A reason never travels over
# the network, never authorizes anything and never proves a write boundary; it only
# lets local callers and tests tell otherwise-identical failures apart without
# matching human-readable chat text.
REASONS = frozenset("""
service_unavailable
session_missing
session_foreign
session_superseded
session_terminal
session_expired
session_applying
session_limit
argument_invalid
target_reserved
preread_empty
""".split())

# Exact bridge vocabulary. HTTP/route/phase constraints live in the bridge parser.
BRIDGE_CODE_CATEGORIES = {
    **dict.fromkeys("unauthorized".split(), "backend_auth"),
    **dict.fromkeys("permission_denied argument_permission_denied session_identity_mismatch proposal_session_mismatch scope_expansion protected_inheritance structural_edit_forbidden node_edit_unsupported trust_meta_tampered protected_group invalid_nonce trust_rejected".split(), "authorization"),
    **dict.fromkeys("invalid_request body_too_large method_not_allowed unsupported_media_type not_found unknown_session session_expired session_not_ready holder_not_found holder_limit official_session_unavailable invalid_nonce_format stale_generation snapshot_conflict holder_missing trust_side_effect_conflict".split(), "http"),
    **dict.fromkeys("bridge_busy bridge_closed operation_cancelled socket_unavailable trust_readback_failed backend_not_ready backend_unavailable bytebin_unavailable engine_closed session_limit unsupported operation_timeout rate_limited".split(), "unavailable"),
    **dict.fromkeys("internal_version_incompatible incompatible_bytebin_key".split(), "compatibility"),
    "internal_failure": "internal",
}
BRIDGE_FAULT_CODES = frozenset(BRIDGE_CODE_CATEGORIES)
BRIDGE_CODE_CATEGORIES = MappingProxyType(BRIDGE_CODE_CATEGORIES)


def _token(value: object, allowed: frozenset, label: str) -> None:
    if type(value) is not str or value not in allowed:
        raise ValueError("Invalid " + label)


@dataclass(frozen=True)
class Fault:
    category: str
    phase: str
    source: str
    status: int | None = None
    code: str | None = None
    attempts: int | None = None
    requests: int | None = None
    # Advisory server cooldown in seconds. Trailing field so positional callers
    # of the six established fields keep working unchanged.
    retry_after: float | None = None
    # Local diagnostic detail. Trailing for the same positional-compatibility
    # reason as retry_after. Only distinguishes local causes; it is never sent,
    # never compared against the bridge vocabulary and never grants anything.
    reason: str | None = None

    def __post_init__(self) -> None:
        _token(self.category, CATEGORIES, "fault category")
        _token(self.phase, PHASES, "fault phase")
        _token(self.source, SOURCES, "fault source")
        if self.status is not None and (type(self.status) is not int or not 100 <= self.status <= 599):
            raise ValueError("Invalid fault status")
        if self.code is not None:
            _token(self.code, BRIDGE_FAULT_CODES, "fault code")
        if self.reason is not None:
            _token(self.reason, REASONS, "fault reason")
        for value in (self.attempts, self.requests):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("Invalid fault count")
        # Reject bool explicitly: it is an int subclass but not a duration.
        if self.retry_after is not None and (type(self.retry_after) is bool
                                             or not isinstance(self.retry_after, (int, float))):
            raise ValueError("Invalid fault retry_after")
        if self.retry_after is not None:
            try:
                finite = math.isfinite(self.retry_after)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("Invalid fault retry_after") from None
            if not finite or self.retry_after < 0:
                raise ValueError("Invalid fault retry_after")


@dataclass(frozen=True)
class CheckResult:
    allowed: bool
    decision_results: Mapping[str, str]
    fault: Fault | None = None

    def __post_init__(self) -> None:
        if type(self.allowed) is not bool or not isinstance(self.decision_results, Mapping):
            raise ValueError("Invalid check result")
        checked = dict(self.decision_results)
        if any(type(k) is not str or not k or type(v) is not str or v not in ("true", "false", "undefined") for k, v in checked.items()):
            raise ValueError("Invalid decision results")
        if self.fault is not None and not isinstance(self.fault, Fault):
            raise ValueError("Invalid check fault")
        if self.fault is not None and self.allowed:
            raise ValueError("A faulty check cannot grant permission")
        object.__setattr__(self, "decision_results", MappingProxyType(checked))


@dataclass(frozen=True)
class OperationResult:
    outcome: str
    write_attempted: bool
    completed_steps: tuple[str, ...] = ()
    fault: Fault | None = None
    secondary: tuple[Fault, ...] = ()
    delivery: str = "pending"

    def __post_init__(self) -> None:
        _token(self.outcome, OUTCOMES, "operation outcome")
        if type(self.write_attempted) is not bool:
            raise ValueError("Invalid write boundary")
        if self.outcome in ("unknown", "partial") and not self.write_attempted:
            raise ValueError("Uncertain writes require a write boundary")
        if self.outcome == "not_started" and self.write_attempted:
            raise ValueError("Not started cannot cross a write boundary")
        if isinstance(self.completed_steps, (str, bytes)) or isinstance(self.secondary, (str, bytes)):
            raise ValueError("Invalid result collection")
        steps, secondary = tuple(self.completed_steps), tuple(self.secondary)
        for step in steps:
            _token(step, PHASES, "completed step")
        if self.fault is not None and not isinstance(self.fault, Fault):
            raise ValueError("Invalid operation fault")
        if any(not isinstance(item, Fault) for item in secondary):
            raise ValueError("Invalid secondary fault")
        _token(self.delivery, frozenset(("pending", "sent", "failed")), "delivery state")
        object.__setattr__(self, "completed_steps", steps)
        object.__setattr__(self, "secondary", secondary)
