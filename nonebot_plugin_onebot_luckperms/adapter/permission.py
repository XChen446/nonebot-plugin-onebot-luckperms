from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Optional

from nonebot import get_plugin_config
from nonebot.adapters import Bot, Event
from nonebot.permission import Permission

from ..backend.models import ContextSet, PermissionDecision, QueryOptions
from ..backend.runtime import get_backend
from ..config import OBLPConfig
from ..core.context_provider import collect_contexts
from .context import LPContext, set_context, _CheckBox, _check_box, _lp_context
from .identity import Identity, canonical_platform, get_resolver, subject_uuid


def _node_keys(node_keys: tuple[str, ...]) -> tuple[str, ...]:
    if not node_keys or any(not isinstance(k, str) or not k or k != k.strip() for k in node_keys):
        raise ValueError("at least one nonempty permission key is required")
    return tuple(dict.fromkeys(node_keys))


async def _check(bot: Bot, event: Event, node_keys: tuple[str, ...], mode: str,
                 contexts: object = None) -> bool:
    # Never leak a previous request/check snapshot into a rejected check.
    set_context(None)
    backend = get_backend()
    resolver = get_resolver()
    if backend is None or resolver is None:
        return False
    try:
        node_keys = _node_keys(node_keys)
        timeout = get_plugin_config(OBLPConfig).oblp_context_timeout

        async def prepare() -> tuple[Identity, str, QueryOptions]:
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
            ctx = await collect_contexts(bot, event, ContextSet.from_pairs(pairs), contexts, timeout=timeout)
            return identity, subject_id, QueryOptions(mode="contextual", contexts=ctx)

        identity, subject_id, options = await asyncio.wait_for(prepare(), timeout=timeout)
        decisions: dict[str, PermissionDecision] = {}
        # No short-circuit: a transport/protocol failure in any requested check
        # denies the entire facade, even if another permission returned true.
        for key in node_keys:
            decision = await backend.check(subject_id, key, options)
            if not isinstance(decision, PermissionDecision) or decision.result not in {"true", "false", "undefined"}:
                raise ValueError("invalid permission decision")
            decisions[key] = decision
        allowed = [key for key, decision in decisions.items() if decision.allowed]
        result = bool(allowed) if mode == "any" else len(allowed) == len(node_keys)
        matched = (",".join(allowed) if mode == "all" else allowed[0]) if result else None
        set_context(LPContext(subject_id=subject_id, identity=identity,
                              query_options=options, decisions=decisions, matched_node=matched), bot=bot, event=event)
        return result
    except asyncio.CancelledError:
        raise
    except Exception:
        # Fail closed for backend 404, timeout, malformed responses, providers,
        # config and identity failures. Do not expose raw response/exception text.
        return False


async def check_permission(bot: Bot, event: Event, node_key: str,
                           contexts: Optional[ContextSet] = None) -> bool:
    return await _check(bot, event, (node_key,), "single", contexts)


def _checker_factory(node_keys: tuple[str, ...], mode: str,
                     contexts: Optional[ContextSet] = None):
    keys = _node_keys(node_keys)

    async def checker(bot: Bot, event: Event) -> bool:
        return await _check(bot, event, keys, mode, contexts)

    return checker


class _LPCheckerPermission(Permission):
    """Bridge child-task evidence to the task running the actual matcher.

    Authorization and concurrent checker execution remain NoneBot's own.
    Only one exact snapshot may be published; OR with multiple LP checkers
    has no unambiguous LPContext and therefore publishes None.
    """

    async def __call__(self, bot: Bot, event: Event, stack=None, dependency_cache=None) -> bool:
        _lp_context.set(None)
        box = _CheckBox()
        token = _check_box.set(box)
        try:
            result = await super().__call__(bot, event, stack, dependency_cache)
        finally:
            _check_box.reset(token)
        if result and len(box.snapshots) == 1 and box.snapshots[0].matched_node is not None:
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
