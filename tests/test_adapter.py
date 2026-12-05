"""Adapter delegation tests, not real official-backend semantic verification."""
import asyncio
from types import SimpleNamespace
from uuid import UUID

import pytest
from nonebot.permission import Permission
from nonebot.adapters.onebot.v11 import Adapter, Bot, GroupMessageEvent, PrivateMessageEvent
from nonebot import get_driver
from nonebot.matcher import Matcher
from nonebot.message import check_and_run_matcher
from nonebot.rule import Rule

from nonebot_plugin_onebot_luckperms.adapter import (
    Identity, OneBotV11Resolver, check_permission, get_context, require,
    require_all, require_any, set_resolver, subject_for_user, subject_username, subject_uuid,
)
from nonebot_plugin_onebot_luckperms.adapter import permission as adapter_permission
from nonebot_plugin_onebot_luckperms.adapter.context import set_context, set_check_result, get_check_result
from nonebot_plugin_onebot_luckperms.backend.models import BackendHTTPError, ContextSet, PermissionDecision, PermissionNode
from nonebot_plugin_onebot_luckperms.backend.runtime import set_backend
from nonebot_plugin_onebot_luckperms.backend.client import LuckPermsClient
from nonebot_plugin_onebot_luckperms.core.context_provider import clear_providers, register_context_provider


BOT = SimpleNamespace(self_id="900", config=SimpleNamespace(superusers=set()))


class Resolver:
    async def resolve(self, bot, event):
        return Identity("42", "onebot_v11", group_id=str(event), role="member")


class FakeBackend(LuckPermsClient):
    def __init__(self, results=("true",)):
        self.results = iter(results)
        self.calls = []

    async def check(self, subject_id, permission, options, *, kind="user"):
        self.calls.append((subject_id, permission, options, kind))
        result = next(self.results)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, PermissionDecision):
            return result
        return PermissionDecision(result=result, node=None)


@pytest.fixture(autouse=True)
def reset_adapter():
    set_resolver(Resolver())
    set_context(None)
    clear_providers()
    set_backend(None)
    yield
    set_backend(None)
    set_resolver(None)
    set_context(None)
    clear_providers()


def test_subject_identity_mapping_and_explicit_uuid():
    private = Identity("42", "onebot_v11_private")
    group = Identity("42", "onebot_v11", group_id="1", role="owner")
    assert subject_uuid(private) == subject_uuid(group) == subject_for_user("42")
    assert subject_for_user("42", "other") != subject_for_user("42")
    assert subject_for_user("a,b", "c") != subject_for_user("b", "c,a")
    explicit = "11111111-1111-4111-8111-111111111111"
    assert subject_for_user("uuid:" + explicit) == explicit
    assert subject_for_user(explicit) != explicit
    assert subject_username(explicit) == "ob" + UUID(explicit).hex[:14]
    with pytest.raises(ValueError):
        subject_uuid(Identity("uuid:" + explicit, "onebot_v11"))


def make_event(group=None, role="member"):
    data = dict(time=1, self_id=900, post_type="message", message_type="private" if group is None else "group",
                sub_type="friend" if group is None else "normal", message_id=1, user_id=42,
                message=[], raw_message="", font=0, sender={"user_id": 42, "nickname": "test"})
    if group is not None:
        data.update(group_id=group)
        data["sender"]["role"] = role
    return (PrivateMessageEvent if group is None else GroupMessageEvent)(**data)


@pytest.mark.parametrize("superuser", ["42", "onebot:42"])
async def test_v11_superusers_does_not_override_actual_role(superuser):
    resolver = OneBotV11Resolver()
    private = await resolver.resolve(BOT, make_event())
    owner = await resolver.resolve(BOT, make_event(1, "owner"))
    assert subject_uuid(private) == subject_uuid(owner)
    assert owner.group_id == "1" and owner.role == "owner"
    bot = SimpleNamespace(self_id="900", config=SimpleNamespace(superusers={superuser}))
    set_resolver(resolver)
    backend = FakeBackend(("false",))
    set_backend(backend)
    assert not await check_permission(bot, make_event(1), "luckperms.user.permission")
    assert backend.calls[0][2].contexts.to_dict()["role"] == "member"


@pytest.mark.parametrize("result,expected", [("true", True), ("false", False), ("undefined", False)])
async def test_exact_decisions_and_context_snapshot(result, expected):
    backend = FakeBackend((result,))
    set_backend(backend)
    assert await check_permission(BOT, 1, "plugin.x") is expected
    subject, key, opts, kind = backend.calls[0]
    assert subject == subject_for_user("42") and key == "plugin.x" and kind == "user"
    assert opts.contexts.to_dict() == {"platform": "onebot_v11", "user_id": "42", "role": "member", "group_id": "1", "bot_id": "900"}
    snapshot = get_context()
    assert snapshot.subject_id == subject and snapshot.decisions["plugin.x"].result == result
    assert not hasattr(snapshot, "resolved_nodes") and not hasattr(snapshot, "user")
    with pytest.raises(TypeError):
        snapshot.decisions["forged"] = PermissionDecision(result="true", node=None)


async def test_two_groups_revocation_and_expiry_do_not_reuse_python_results():
    expired = PermissionNode(key="plugin.x", expiry=1)
    backend = FakeBackend((PermissionDecision(result="true", node=expired), "false", "undefined", "false"))
    set_backend(backend)
    # Adapter follows the server result; it does not evaluate expiry locally.
    assert await check_permission(BOT, 1, "plugin.x")
    assert not await check_permission(BOT, 2, "plugin.x")
    assert not await check_permission(BOT, 1, "plugin.x")
    assert not await check_permission(BOT, 1, "plugin.x")
    assert len(backend.calls) == 4
    assert backend.calls[0][0] == backend.calls[1][0]
    assert backend.calls[0][2].contexts.to_dict()["group_id"] == "1"
    assert backend.calls[1][2].contexts.to_dict()["group_id"] == "2"


@pytest.mark.parametrize("error", [RuntimeError("offline"), TimeoutError(), ValueError("malformed"), BackendHTTPError(404)])
async def test_backend_errors_deny_and_clear_previous_snapshot(error):
    backend = FakeBackend(("true", error))
    set_backend(backend)
    assert await check_permission(BOT, 1, "plugin.x")
    assert get_context() is not None
    assert not await check_permission(BOT, 1, "plugin.x")
    assert get_context() is None


async def test_malformed_response_and_caller_cancellation():
    class Malformed(FakeBackend):
        async def check(self, *args):
            return SimpleNamespace(result="true", allowed=True)
    set_backend(Malformed())
    assert not await check_permission(BOT, 1, "plugin.x")
    assert get_context() is None
    set_backend(FakeBackend((asyncio.CancelledError(),)))
    with pytest.raises(asyncio.CancelledError):
        await check_permission(BOT, 1, "plugin.x")


async def test_contextvars_isolate_concurrent_event_checks():
    class Concurrent(FakeBackend):
        async def check(self, subject_id, permission, options):
            await asyncio.sleep(0)
            return PermissionDecision(result="true", node=None)
    set_backend(Concurrent())
    async def request(group):
        assert await check_permission(BOT, group, "plugin.x")
        await asyncio.sleep(0)
        return get_context().query_options.contexts.to_dict()["group_id"]
    assert await asyncio.gather(request(1), request(2)) == ["1", "2"]
    assert get_context() is None


async def test_missing_initialization_deny():
    assert not await check_permission(BOT, 1, "plugin.x")
    set_backend(FakeBackend())
    set_resolver(None)
    assert not await check_permission(BOT, 1, "plugin.x")


async def test_require_facades_delegate_all_exact_nodes():
    bot = Bot(Adapter(get_driver()), self_id="900")
    event = make_event(1)
    for factory, results, expected in [(require_any, ("false", "true"), True),
                                       (require_all, ("true", "false"), False),
                                       (require_all, ("true", "true"), True)]:
        backend = FakeBackend(results)
        set_backend(backend)
        facade = factory("a", "b")
        assert isinstance(facade, Permission)
        assert await facade(bot, event) is expected
        assert [call[1] for call in backend.calls] == ["a", "b"]
    set_backend(FakeBackend(("true", RuntimeError("offline"))))
    assert not await require_any("a", "b")(bot, event)
    set_backend(FakeBackend())
    assert await require("x")(bot, event)
    with pytest.raises(ValueError):
        require_all()
    with pytest.raises(ValueError):
        require_any()


async def test_custom_provider_multivalues_reach_backend_unchanged():
    class Multi:
        context_keys = {"tenant"}
        async def __call__(self, bot, event, ctx):
            return {"tenant": ["a", "b"]}
    register_context_provider(Multi())
    backend = FakeBackend()
    set_backend(backend)
    assert await check_permission(BOT, 1, "plugin.x", ContextSet.from_dict({"region": "east"}))
    pairs = backend.calls[0][2].contexts.to_pairs()
    assert {(p["key"], p["value"]) for p in pairs if p["key"] == "tenant"} == {("tenant", "a"), ("tenant", "b")}
    assert {"key": "region", "value": "east"} in pairs


async def test_reserved_context_override_and_bad_provider_deny_before_backend():
    backend = FakeBackend()
    set_backend(backend)
    assert not await check_permission(BOT, 1, "x", ContextSet.from_dict({"role": "owner"}))
    class Forged:
        context_keys = {"tenant"}
        async def __call__(self, bot, event, ctx):
            return {"role": "owner"}
    register_context_provider(Forged())
    assert not await check_permission(BOT, 1, "x")
    assert not backend.calls


async def test_real_matcher_permission_to_handler_handoff_and_failure_cleanup():
    set_resolver(OneBotV11Resolver())
    bot = Bot(Adapter(get_driver()), self_id="900")
    seen = []
    async def handler():
        ctx = get_context()
        seen.append(ctx)
    matcher_type = Matcher.new(type_="message", rule=Rule(), permission=require("x"), handlers=[handler])
    try:
        set_backend(FakeBackend(("true", "false", RuntimeError("offline"))))
        event = make_event(1)
        assert await matcher_type.check_perm(bot, event)
        assert get_context().decisions["x"].allowed
        await matcher_type().run(bot, event, {})
        assert seen[0].query_options.contexts.to_dict()["group_id"] == "1"
        assert not await matcher_type.check_perm(bot, event)
        assert get_context() is None
        assert not await matcher_type.check_perm(bot, event)
        assert get_context() is None
    finally:
        matcher_type.destroy()


async def test_same_event_concurrent_matchers_and_events_isolate_handler_evidence():
    set_resolver(OneBotV11Resolver())
    class Concurrent(FakeBackend):
        async def check(self, subject_id, permission, options):
            await asyncio.sleep(0)
            return PermissionDecision(result="true", node=None)
    set_backend(Concurrent())
    bot = Bot(Adapter(get_driver()), self_id="900")
    seen = []
    async def handler():
        await asyncio.sleep(0)
        ctx = get_context()
        seen.append((tuple(ctx.decisions), ctx.query_options.contexts.to_dict()["group_id"]))
    first = Matcher.new(type_="message", rule=Rule(), permission=require("a"), handlers=[handler])
    second = Matcher.new(type_="message", rule=Rule(), permission=require("b"), handlers=[handler])
    try:
        same_event = make_event(1)
        await asyncio.gather(check_and_run_matcher(first, bot, same_event, {}),
                             check_and_run_matcher(second, bot, same_event, {}),
                             check_and_run_matcher(first, bot, make_event(2), {}))
        assert set(seen) == {(("a",), "1"), (("b",), "1"), (("a",), "2")}
        assert get_context() is None
    finally:
        first.destroy()
        second.destroy()


async def test_shared_permission_concurrent_matchers_and_failed_handoff_cleanup():
    set_resolver(OneBotV11Resolver())
    bot = Bot(Adapter(get_driver()), self_id="900")
    event = make_event(1)
    permission = require("x")
    seen = []
    async def handler():
        seen.append(get_context())
    first = Matcher.new(type_="message", rule=Rule(), permission=permission, handlers=[handler])
    second = Matcher.new(type_="message", rule=Rule(), permission=permission, handlers=[handler])
    try:
        set_backend(FakeBackend(("true", "true")))
        await asyncio.gather(check_and_run_matcher(first, bot, event, {}),
                             check_and_run_matcher(second, bot, event, {}))
        assert len(seen) == 2 and all(tuple(ctx.decisions) == ("x",) for ctx in seen)
        for failure in ("false", RuntimeError("offline"), asyncio.CancelledError()):
            set_backend(FakeBackend(("true", failure)))
            assert await permission(bot, event)
            assert get_context() is not None
            # AnyIO treats an individual checker CancelledError as child
            # cancellation; NoneBot returns False. Evidence must still clear.
            assert not await permission(bot, event)
            assert get_context() is None
        async def native_true():
            return True
        native_or = Permission(native_true) | permission
        assert type(native_or) is type(permission)
        set_backend(FakeBackend(("true", "false")))
        assert await permission(bot, event)
        assert await native_or(bot, event)
        assert get_context() is None
    finally:
        first.destroy()
        second.destroy()


async def test_permission_caller_cancellation_clears_parent_snapshot():
    set_resolver(OneBotV11Resolver())
    bot = Bot(Adapter(get_driver()), self_id="900")
    event = make_event(1)
    permission = require("x")
    entered = asyncio.Event()
    class Slow(FakeBackend):
        async def check(self, *args):
            entered.set()
            await asyncio.sleep(100)
    async def request():
        set_backend(FakeBackend())
        assert await permission(bot, event)
        set_backend(Slow())
        try:
            await permission(bot, event)
        except asyncio.CancelledError:
            assert get_context() is None
            raise
    task = asyncio.create_task(request())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_identity_snapshot_is_not_resolver_mutable_object():
    identity = Identity("42", "onebot_v11", group_id="1", extra={"nested": {"trusted": True}})
    class SharedResolver:
        async def resolve(self, bot, event):
            return identity
    set_resolver(SharedResolver())
    set_backend(FakeBackend())
    assert await check_permission(BOT, 1, "x")
    identity.role = "owner"
    identity.extra["nested"]["trusted"] = False
    assert get_context().identity.role == "member"
    assert get_context().identity.extra["nested"]["trusted"] is True


async def test_native_or_semantics_and_ambiguous_or_context():
    set_resolver(OneBotV11Resolver())
    bot = Bot(Adapter(get_driver()), self_id="900")
    event = make_event(1)
    async def native_true():
        return True
    set_backend(FakeBackend(("false",)))
    assert await (require("x") | Permission(native_true))(bot, event)
    assert get_context() is None  # Native grant is not LuckPerms evidence.
    set_backend(FakeBackend(("true", "true")))
    assert await (require("x") | require("y"))(bot, event)
    assert get_context() is None  # Multiple snapshots have no single check origin.
    set_backend(FakeBackend(("true", "true")))
    assert await require("old")(bot, event)
    seen = []
    async def handler():
        seen.append(get_context())
    native_left = Matcher.new(type_="message", rule=Rule(), permission=Permission(native_true) | require("x"), handlers=[handler])
    try:
        await check_and_run_matcher(native_left, bot, event, {})
        assert len(seen) == 1 and tuple(seen[0].decisions) == ("x",)
        # Python prioritizes subclass __ror__, preserving the wrapper for native-left OR.
    finally:
        native_left.destroy()
    set_backend(FakeBackend(("true", "true")))
    assert await require("old")(bot, event)
    plain = Matcher.new(type_="message", rule=Rule(), permission=Permission(*require("x").checkers), handlers=[handler])
    try:
        await check_and_run_matcher(plain, bot, event, {})
        assert seen[-1] is None  # Erased bridge cannot reuse the previous snapshot.
    finally:
        plain.destroy()


async def test_configured_context_timeout_covers_provider_and_resolver(monkeypatch):
    monkeypatch.setattr(adapter_permission, "get_plugin_config", lambda _: SimpleNamespace(oblp_context_timeout=0.01))
    backend = FakeBackend()
    set_backend(backend)
    class Slow:
        context_keys = {"tenant"}
        async def __call__(self, bot, event, ctx):
            await asyncio.sleep(1)
            return {"tenant": "a"}
    register_context_provider(Slow())
    assert not await check_permission(BOT, 1, "x")
    clear_providers()
    class SlowResolver:
        async def resolve(self, bot, event):
            await asyncio.sleep(1)
            return Identity("42", "onebot_v11")
    set_resolver(SlowResolver())
    assert not await check_permission(BOT, 1, "x")
    assert not backend.calls

async def test_context_and_diagnostic_bindings_set_clear_and_validate_independently():
    from nonebot.internal.matcher import current_bot, current_event, current_matcher
    from nonebot_plugin_onebot_luckperms.adapter.context import _CheckBox, _check_box
    set_backend(FakeBackend())
    assert await check_permission(BOT, 1, 'x')
    ctx, result = get_context(), get_check_result()
    first, second = object(), object()
    set_context(ctx, bot=BOT, event=1, permission=first)
    set_check_result(result, bot=BOT, event=1, permission=second)
    tokens = (current_bot.set(BOT), current_event.set(1), current_matcher.set(SimpleNamespace(permission=first)))
    try:
        assert get_context() is ctx and get_check_result() is None
        current_matcher.get().permission = second
        assert get_context() is None and get_check_result() is result
        current_event.set(2)
        assert get_context() is None and get_check_result() is None
    finally:
        current_bot.reset(tokens[0])
        current_event.reset(tokens[1])
        current_matcher.reset(tokens[2])
    set_context(None)
    assert get_context() is None and get_check_result() is result
    set_context(ctx)
    set_check_result(None)
    assert get_context() is ctx and get_check_result() is None
    set_check_result(result)
    async def child():
        assert get_context() is None and get_check_result() is None
    await asyncio.create_task(child())
    box = _CheckBox()
    token = _check_box.set(box)
    try:
        set_context(ctx)
        set_check_result(result)
        set_context(None)
        set_check_result(None)
        assert box.snapshots == [ctx] and box.results == [result]
        assert get_context() is ctx and get_check_result() is result
    finally:
        _check_box.reset(token)
        set_context(None)
        set_check_result(None)
