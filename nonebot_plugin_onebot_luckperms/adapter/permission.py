from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Optional

from nonebot import get_plugin_config
from nonebot.adapters import Bot, Event
from nonebot.permission import Permission

from ..backend.models import ContextSet, PermissionDecision, QueryOptions, BackendError
from ..faults import Fault, CheckResult
from ..message import report_fault
from dataclasses import replace
import math
from ..backend.runtime import get_backend
from ..config import OBLPConfig
from ..core.context_provider import collect_contexts
from .context import (LPContext, set_context, _CheckBox, _check_box, _lp_context,
                      set_check_result, get_check_result, _check_result)
from .identity import Identity, canonical_platform, get_resolver, subject_uuid


_subject_observer = None


def set_subject_observer(observer) -> None:
    """Install a hook that sees every subject the plugin resolves for a check.

    Every authorization path - chat commands, the editor, NoneBot Permission
    objects - passes through ``prepare()`` below, so this is the one place where
    "the plugin just had to look somebody up" is observable.
    """
    global _subject_observer
    _subject_observer = observer


def _node_keys(node_keys: tuple[str, ...]) -> tuple[str, ...]:
    if not node_keys or any(not isinstance(k, str) or not k or k != k.strip() for k in node_keys):
        raise ValueError("at least one nonempty permission key is required")
    return tuple(dict.fromkeys(node_keys))


async def _check_result_core(bot: Bot, event: Event, node_keys: tuple[str, ...], mode: str,
                             contexts: object = None) -> CheckResult:
    # Never leak a previous request/check snapshot into a rejected check.
    set_context(None)
    set_check_result(None)
    decisions: dict[str, PermissionDecision] = {}
    phase, category = "initialize", "not_initialized"
    try:
        backend = get_backend()
        resolver = get_resolver()
        if backend is None or resolver is None:
            result = CheckResult(False, {}, Fault(category, phase, "adapter"))
            set_check_result(result, bot=bot, event=event)
            return result
        phase, category = "permission_check", "arguments"
        node_keys = _node_keys(node_keys)
        phase, category = "initialize", "configuration"
        timeout = get_plugin_config(OBLPConfig).oblp_context_timeout
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("invalid context timeout")

        async def prepare() -> tuple[Identity, str, QueryOptions]:
            nonlocal phase, category
            phase, category = "identity", "identity"
            identity = deepcopy(await resolver.resolve(bot, event))
            subject_id = subject_uuid(identity)
            if identity.role not in {"member", "admin", "owner"}:
                raise ValueError("invalid identity role")
            bot_id = str(bot.self_id)
            if not bot_id:
                raise ValueError("missing bot id")
            pairs = [{"key": "platform", "value": canonical_platform(identity.platform)},
                     {"key": "user_id", "value": identity.user_id},
                     {"key": "role", "value": identity.role},
                     {"key": "bot_id", "value": bot_id}]
            if identity.group_id is not None:
                if not isinstance(identity.group_id, str) or not identity.group_id:
                    raise ValueError("invalid group identity")
                pairs.append({"key": "group_id", "value": identity.group_id})
            phase, category = "context", "context"
            ctx = await collect_contexts(bot, event, ContextSet.from_pairs(pairs), contexts, timeout=timeout)
            return identity, subject_id, QueryOptions(mode="contextual", contexts=ctx)

        identity, subject_id, options = await asyncio.wait_for(prepare(), timeout=timeout)
        observer = _subject_observer
        if observer is not None:
            try:
                await observer(identity, subject_id, event)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Recording who was looked up is auxiliary: it must never decide
                # the authorization result or replace the real fault.
                pass
        phase, category = "permission_check", "internal"
        # No short-circuit: a transport/protocol failure in any requested check
        # denies the entire facade, even if another permission returned true.
        for key in node_keys:
            decision = await backend.check(subject_id, key, options)
            if not isinstance(decision, PermissionDecision) or decision.result not in {"true", "false", "undefined"}:
                from ..backend.models import BackendProtocolError
                raise BackendProtocolError("invalid permission decision", fault=Fault("protocol", phase, "adapter"))
            decisions[key] = decision
        allowed = [key for key, decision in decisions.items() if decision.allowed]
        result = bool(allowed) if mode == "any" else len(allowed) == len(node_keys)
        matched = (",".join(allowed) if mode == "all" else allowed[0]) if result else None
        set_context(LPContext(subject_id=subject_id, identity=identity,
                              query_options=options, decisions=decisions, matched_node=matched), bot=bot, event=event)
        checked = CheckResult(result, {key: d.result for key, d in decisions.items()})
        set_check_result(checked, bot=bot, event=event)
        return checked
    except asyncio.CancelledError:
        box = _check_box.get()
        if box is not None:
            box.cancelled = True
        set_context(None)
        set_check_result(None)
        raise
    except Exception as exc:
        if isinstance(exc, asyncio.TimeoutError) and phase in {"identity", "context"}:
            category, phase = "context", "context"
        fault = exc.fault if isinstance(exc, BackendError) and isinstance(exc.fault, Fault) else Fault(category, phase, "adapter")
        if isinstance(exc, BackendError) and fault.phase == "read":
            fault = replace(fault, phase=phase)
        checked = CheckResult(False, {key: d.result for key, d in decisions.items()}, fault)
        set_check_result(checked, bot=bot, event=event)
        try:
            report_fault(fault)
        except Exception:
            pass
        return checked


async def check_permission_result(bot: Bot, event: Event, node_key: str,
                                  contexts: Optional[ContextSet] = None) -> CheckResult:
    return await _check_result_core(bot, event, (node_key,), "single", contexts)


async def check_permission(bot: Bot, event: Event, node_key: str,
                           contexts: Optional[ContextSet] = None) -> bool:
    return (await _check_result_core(bot, event, (node_key,), "single", contexts)).allowed


def _checker_factory(node_keys: tuple[str, ...], mode: str,
                     contexts: Optional[ContextSet] = None):
    keys = _node_keys(node_keys)

    async def checker(bot: Bot, event: Event) -> bool:
        return (await _check_result_core(bot, event, keys, mode, contexts)).allowed

    return checker


class _LPCheckerPermission(Permission):
    """Bridge child-task evidence to the task running the actual matcher.

    Authorization and concurrent checker execution remain NoneBot's own.
    Only one exact snapshot may be published; OR with multiple LP checkers
    has no unambiguous LPContext and therefore publishes None.
    """

    async def __call__(self, bot: Bot, event: Event, stack=None, dependency_cache=None) -> bool:
        _lp_context.set(None)
        _check_result.set(None)
        box = _CheckBox()
        token = _check_box.set(box)
        try:
            result = await super().__call__(bot, event, stack, dependency_cache)
        finally:
            _check_box.reset(token)
        if not box.cancelled and len(box.results) == 1:
            set_check_result(box.results[0], bot=bot, event=event, permission=self)
        if not box.cancelled and result and len(box.snapshots) == 1 and box.snapshots[0].matched_node is not None:
            set_context(box.snapshots[0], bot=bot, event=event, permission=self)
        return result

    def __or__(self, other):
        if other is None:
            return self
        checkers = other.checkers if isinstance(other, Permission) else (other,)
        return _LPCheckerPermission(*self.checkers, *checkers)

    def __ror__(self, other):
        return self.__or__(other)


def require(node_key: str, contexts: Optional[ContextSet] = None) -> Permission:
    return _LPCheckerPermission(_checker_factory((node_key,), "single", contexts))


def require_any(*node_keys: str, contexts: Optional[ContextSet] = None) -> Permission:
    return _LPCheckerPermission(_checker_factory(node_keys, "any", contexts))


def require_all(*node_keys: str, contexts: Optional[ContextSet] = None) -> Permission:
    return _LPCheckerPermission(_checker_factory(node_keys, "all", contexts))
