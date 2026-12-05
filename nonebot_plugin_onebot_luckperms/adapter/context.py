from __future__ import annotations

import asyncio
import contextvars
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Generic, Mapping, Optional, TypeVar

from ..backend.models import PermissionDecision, QueryOptions
from ..faults import CheckResult
from .identity import Identity


@dataclass(frozen=True)
class LPContext:
    """Evidence of exact checks only, never an effective-node snapshot."""
    subject_id: str
    identity: Identity
    query_options: QueryOptions
    decisions: Mapping[str, PermissionDecision] = field(default_factory=dict)
    matched_node: Optional[str] = None
    timestamp: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "decisions", MappingProxyType(dict(self.decisions)))


_T = TypeVar("_T")


@dataclass(frozen=True)
class _Binding(Generic[_T]):
    value: _T
    bot: object
    event: object
    permission: object = None
    matcher: object = None
    task: object = None


# Each Permission invocation creates its own box BEFORE NoneBot spawns checker
# tasks. Children inherit this reference, not an unrelated ContextVar assignment.
@dataclass
class _CheckBox:
    snapshots: list[LPContext] = field(default_factory=list)
    results: list[CheckResult] = field(default_factory=list)
    cancelled: bool = False


_check_result: contextvars.ContextVar[Optional[_Binding[CheckResult]]] = contextvars.ContextVar("oblp_check_result", default=None)


def set_check_result(result: Optional[CheckResult], *, bot=None, event=None, permission=None) -> None:
    box = _check_box.get()
    if box is not None:
        if result is not None:
            box.results.append(result)
        return
    from nonebot.internal.matcher import current_matcher
    _check_result.set(None if result is None else _Binding(
        result, bot, event, permission, current_matcher.get(None), asyncio.current_task()))


def get_check_result() -> Optional[CheckResult]:
    """Diagnostic only; never authorization evidence or cross-task state."""
    return _bound_value(_check_result.get())


def _bound_value(bound: Optional[_Binding[_T]]) -> Optional[_T]:
    if bound is None or bound.task is not asyncio.current_task():
        return None
    from nonebot.internal.matcher import current_bot, current_event, current_matcher
    matcher = current_matcher.get(None)
    if matcher is not None:
        if current_bot.get(None) is not bound.bot or current_event.get(None) is not bound.event:
            return None
        if bound.permission is not None:
            if matcher.permission is not bound.permission:
                return None
        elif matcher is not bound.matcher:
            return None
    return bound.value


_check_box: contextvars.ContextVar[Optional[_CheckBox]] = contextvars.ContextVar("oblp_check_box", default=None)
_lp_context: contextvars.ContextVar[Optional[_Binding[LPContext]]] = contextvars.ContextVar("oblp_context", default=None)


def get_context() -> Optional[LPContext]:
    """Read this task's evidence, validating the active NoneBot handler event.

    Native OR composition preserves our wrapper via reflected __ror__.
    Manually reconstructing a plain Permission from checkers erases the bridge;
    no evidence is returned in that handler rather than an old check snapshot.
    Outside a handler, only a direct check/wrapped Permission call in this task
    publishes evidence. An ambiguous OR (multiple passing LP checkers) exposes
    no single snapshot.
    """
    return _bound_value(_lp_context.get())


def set_context(ctx: Optional[LPContext], *, bot: object = None, event: object = None,
                permission: object = None) -> None:
    box = _check_box.get()
    if box is not None:
        if ctx is not None:
            box.snapshots.append(ctx)
        return
    from nonebot.internal.matcher import current_matcher
    _lp_context.set(None if ctx is None else _Binding(ctx, bot, event, permission, current_matcher.get(None), asyncio.current_task()))
