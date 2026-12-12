"""Context-boundary tests. Fake providers do not validate LuckPerms semantics."""
import asyncio

import pytest

from nonebot_plugin_onebot_luckperms.backend.models import ContextSet
from nonebot_plugin_onebot_luckperms.core.context_provider import (
    ContextProviderError, DuplicateProviderError, RESERVED_CONTEXT_KEYS,
    clear_providers, collect_contexts, get_context_providers, register_context_provider,
)
from nonebot_plugin_onebot_luckperms.core.registry import NodeRegistry, register_node


@pytest.fixture(autouse=True)
def reset_contexts():
    clear_providers()
    NodeRegistry._nodes.clear()
    yield
    clear_providers()
    NodeRegistry._nodes.clear()


class Provider:
    context_keys = {"tenant"}

    def __init__(self, output=None):
        self.output = {"tenant": "a"} if output is None else output

    async def __call__(self, bot, event, current_ctx):
        return self.output


def test_registry_declares_defaults_without_authorizing():
    register_node("plugin.x", "description", default=True)
    assert NodeRegistry.get_default("plugin.x") is True
    assert [info["key"] for info in NodeRegistry.declared_defaults()] == ["plugin.x"]
    info = NodeRegistry.get("plugin.x")
    info["default"] = False
    assert NodeRegistry.get("plugin.x")["default"] is True


def test_conflicting_default_declaration_is_rejected():
    register_node("plugin.y", default=True)
    with pytest.raises(ValueError, match="already registered with default=True"):
        register_node("plugin.y", default=False)
    assert NodeRegistry.get_default("plugin.y") is True


@pytest.mark.parametrize("keys", [None, set(), ["tenant"], {"Role"}, {" role"}, {""}])
def test_declaration_required_and_normalized(keys):
    provider = Provider()
    provider.context_keys = keys
    with pytest.raises(ContextProviderError):
        register_context_provider(provider)
    assert not get_context_providers()


@pytest.mark.parametrize("key", sorted(RESERVED_CONTEXT_KEYS))
def test_reserved_declarations_rejected(key):
    provider = Provider()
    provider.context_keys = {key}
    with pytest.raises(ContextProviderError):
        register_context_provider(provider)


def test_duplicate_key_and_registration_snapshot():
    provider = Provider()
    register_context_provider(provider)
    provider.context_keys.add("unclaimed")
    with pytest.raises(DuplicateProviderError):
        register_context_provider(Provider())
    assert len(get_context_providers()) == 1


async def test_multivalue_preserved_and_provider_sees_trusted_context():
    class Multi(Provider):
        async def __call__(self, bot, event, current_ctx):
            assert current_ctx.to_dict() == {"role": "member", "region": "east"}
            return {"tenant": ["a", "b"]}
    register_context_provider(Multi())
    result = await collect_contexts(None, None, ContextSet.from_dict({"role": "member"}), {"region": "east"})
    assert {(p["key"], p["value"]) for p in result.to_pairs()} == {("role", "member"), ("region", "east"), ("tenant", "a"), ("tenant", "b")}
    with pytest.raises(ValueError):
        result.to_dict()


@pytest.mark.parametrize("output", [{"role": "owner"}, {"other": "yes"}, {"tenant": 1}, {"tenant": ["a", 1]}, {"tenant": ""}, None, []])
async def test_bad_provider_output_fails_closed(output):
    provider = Provider()
    provider.output = output
    register_context_provider(provider)
    with pytest.raises(ContextProviderError):
        await collect_contexts(None, None, ContextSet(), timeout=0.1)


@pytest.mark.parametrize("key", sorted(RESERVED_CONTEXT_KEYS) + ["tenant"])
async def test_base_cannot_override_reserved_or_provider_keys(key):
    register_context_provider(Provider())
    with pytest.raises(ContextProviderError):
        await collect_contexts(None, None, ContextSet(), {key: "forged"})


async def test_declaration_mutation_cannot_expand_keys():
    provider = Provider({"new": "x"})
    register_context_provider(provider)
    provider.context_keys = {"new"}
    with pytest.raises(ContextProviderError):
        await collect_contexts(None, None, ContextSet())


async def test_provider_failure_and_total_timeout_cancel_collection():
    cancelled = asyncio.Event()
    class Slow(Provider):
        async def __call__(self, bot, event, current_ctx):
            try:
                await asyncio.sleep(1)
            finally:
                cancelled.set()
    register_context_provider(Slow())
    with pytest.raises(ContextProviderError):
        await collect_contexts(None, None, ContextSet(), timeout=0.01)
    assert cancelled.is_set()
    clear_providers()
    class Broken(Provider):
        async def __call__(self, bot, event, current_ctx):
            raise RuntimeError("provider failure")
    register_context_provider(Broken())
    with pytest.raises(ContextProviderError):
        await collect_contexts(None, None, ContextSet())


async def test_total_deadline_is_not_reset_for_each_provider():
    class SlowA(Provider):
        context_keys = {"a"}
        async def __call__(self, bot, event, current_ctx):
            await asyncio.sleep(0.04)
            return {"a": "1"}
    class SlowB(Provider):
        context_keys = {"b"}
        async def __call__(self, bot, event, current_ctx):
            await asyncio.sleep(0.04)
            return {"b": "2"}
    register_context_provider(SlowA())
    register_context_provider(SlowB())
    with pytest.raises(ContextProviderError):
        await collect_contexts(None, None, ContextSet(), timeout=0.06)


async def test_caller_cancellation_propagates():
    class Cancel(Provider):
        async def __call__(self, bot, event, current_ctx):
            raise asyncio.CancelledError
    register_context_provider(Cancel())
    with pytest.raises(asyncio.CancelledError):
        await collect_contexts(None, None, ContextSet())
