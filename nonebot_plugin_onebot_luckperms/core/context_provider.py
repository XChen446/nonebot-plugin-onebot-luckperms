from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from typing import Dict, List, Protocol

from nonebot.adapters import Bot, Event

from ..backend.models import ContextSet
from ..faults import Fault

RESERVED_CONTEXT_KEYS = frozenset({"platform", "user_id", "role", "group_id", "bot_id"})


class ContextProviderError(ValueError):
    """Invalid/untrusted contexts or a provider failure; authorization must deny."""

    def __init__(self, *args, fault=None):
        self.fault = fault or Fault("context", "context", "adapter")
        super().__init__(*args)


class DuplicateProviderError(ContextProviderError):
    """A provider key is already owned."""


class ContextProvider(Protocol):
    context_keys: set[str]

    async def __call__(self, bot: Bot, event: Event, current_ctx: ContextSet) -> object: ...


_context_providers: List[ContextProvider] = []
_claimed_keys: Dict[str, ContextProvider] = {}
_declarations: Dict[int, frozenset[str]] = {}


def _key(key: object) -> str:
    if not isinstance(key, str) or not key or key != key.strip() or key != key.lower():
        raise ContextProviderError("context keys must be nonempty normalized lowercase strings")
    return key


def register_context_provider(provider: ContextProvider) -> None:
    declared = getattr(provider, "context_keys", None)
    if not isinstance(declared, (set, frozenset)) or not declared:
        raise ContextProviderError("provider must declare a nonempty context_keys set")
    keys = frozenset(_key(k) for k in declared)
    if keys & RESERVED_CONTEXT_KEYS:
        raise ContextProviderError("provider cannot claim reserved context keys")
    if any(k in _claimed_keys for k in keys) or id(provider) in _declarations:
        raise DuplicateProviderError("provider context key already registered")
    if not callable(provider):
        raise ContextProviderError("provider must be callable")
    _declarations[id(provider)] = keys
    _claimed_keys.update({k: provider for k in keys})
    _context_providers.append(provider)


def get_context_providers() -> List[ContextProvider]:
    return list(_context_providers)


def clear_providers() -> None:
    _context_providers.clear()
    _claimed_keys.clear()
    _declarations.clear()


def _pairs(output: object) -> list[dict[str, str]]:
    if isinstance(output, ContextSet):
        pairs = output.to_pairs()
    elif isinstance(output, Mapping):
        pairs = []
        for key, values in output.items():
            if isinstance(values, str):
                values = [values]
            elif not isinstance(values, (list, tuple, set, frozenset)) or not values:
                raise ContextProviderError("context values must be strings or nonempty string collections")
            for value in values:
                pairs.append({"key": key, "value": value})
    else:
        raise ContextProviderError("contexts must be a mapping or ContextSet")
    for pair in pairs:
        _key(pair["key"])
        if not isinstance(pair["value"], str) or not pair["value"]:
            raise ContextProviderError("context values must be nonempty strings")
    return pairs


async def collect_contexts(bot: Bot, event: Event, trusted: ContextSet,
                           base_contexts: object = None, *, timeout: float = 5.0) -> ContextSet:
    """Validate and merge extension contexts within one total provider deadline.

    Provider declarations are snapshotted at registration. Providers receive an
    isolated copy, so even a mutable protocol implementation cannot change the
    trusted context. Same-key multivalues are retained, never collapsed.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ContextProviderError("context timeout must be positive and finite")
    pairs = _pairs(trusted)
    base_pairs = [] if base_contexts is None else _pairs(base_contexts)
    if any(p["key"] in RESERVED_CONTEXT_KEYS or p["key"] in _claimed_keys for p in base_pairs):
        raise ContextProviderError("base contexts cannot override reserved or provider-owned keys")
    pairs.extend(base_pairs)
    providers = [(p, _declarations[id(p)]) for p in get_context_providers()]

    async def collect() -> ContextSet:
        for provider, declared in providers:
            output = await provider(bot, event, ContextSet.from_pairs([dict(pair) for pair in pairs]))
            extra = _pairs(output)
            if any(p["key"] not in declared or p["key"] in RESERVED_CONTEXT_KEYS for p in extra):
                raise ContextProviderError("provider emitted undeclared or reserved context keys")
            pairs.extend(extra)
        return ContextSet.from_pairs(pairs)

    try:
        return await asyncio.wait_for(collect(), timeout=timeout)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise ContextProviderError("context collection failed") from exc
