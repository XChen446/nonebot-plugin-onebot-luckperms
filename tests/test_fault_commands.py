"""Real adapter/NoneBot and full admin handler boundaries, with local fault injection."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot import get_driver
from nonebot.adapters.onebot.v11 import Adapter, Bot
from nonebot.matcher import Matcher as NBMatcher
from nonebot.message import check_and_run_matcher
from nonebot.permission import Permission
from nonebot.rule import Rule

from nonebot_plugin_onebot_luckperms.adapter import (
    Identity, OneBotV11Resolver, check_permission, check_permission_result,
    get_check_result, get_context, require, require_any, require_all, set_resolver,
)
from nonebot_plugin_onebot_luckperms.adapter import permission as permission_module
from nonebot_plugin_onebot_luckperms.adapter.context import set_context, set_check_result
from nonebot_plugin_onebot_luckperms.backend import BackendError, BackendHTTPError, BackendProtocolError
from nonebot_plugin_onebot_luckperms.backend.client import LuckPermsClient
from nonebot_plugin_onebot_luckperms.backend.models import PermissionDecision, PermissionNode
from nonebot_plugin_onebot_luckperms.backend.runtime import set_backend
from nonebot_plugin_onebot_luckperms.commands import admin
from nonebot_plugin_onebot_luckperms.core.context_provider import clear_providers, register_context_provider
from nonebot_plugin_onebot_luckperms.faults import Fault, OperationResult
from nonebot.adapters.onebot.v11 import GroupMessageEvent


def make_event(group=1):
    return GroupMessageEvent(time=1, self_id=900, post_type="message", message_type="group",
                             sub_type="normal", message_id=1, user_id=42, message=[], raw_message="",
                             font=0, group_id=group, sender={"user_id": 42, "nickname": "test", "role": "member"})


class CheckBackend(LuckPermsClient):
    def __init__(self, values):
        self.values = iter(values)
        self.calls = []

    async def check(self, *args, **kwargs):
        self.calls.append(args)
        value = next(self.values)
        if isinstance(value, BaseException):
            raise value
        return PermissionDecision(value)


@pytest.fixture(autouse=True)
def clean():
    set_context(None)
    set_check_result(None)
    set_backend(None)
    set_resolver(OneBotV11Resolver())
    clear_providers()
    yield
    set_backend(None)
    set_resolver(None)
    clear_providers()
    set_context(None)
    set_check_result(None)


@pytest.fixture
def bot_event():
    return Bot(Adapter(get_driver()), self_id="900"), make_event(1)


@pytest.mark.parametrize("value", ["false", "undefined", "true"])
async def test_bool_and_result_project_one_core_call(bot_event, monkeypatch, value):
    bot, event = bot_event
    backend = CheckBackend([value, value])
    set_backend(backend)
    assert await check_permission(bot, event, "x") is (value == "true")
    result = get_check_result()
    assert dict(result.decision_results) == {"x": value} and result.fault is None
    assert await check_permission_result(bot, event, "x") == result
    assert len(backend.calls) == 2
    async def inherited():
        assert get_check_result() is None and get_context() is None
    await asyncio.create_task(inherited())
    if value == "false":
        fault = Fault("backend_auth", "permission_check", "rest", status=401)
        set_backend(CheckBackend([BackendHTTPError(401, fault=fault)]))
        monkeypatch.setattr(permission_module, "report_fault", lambda *a: (_ for _ in ()).throw(RuntimeError("sink")))
        observed = await check_permission_result(bot, event, "x")
        assert observed.fault is fault and observed.allowed is False
        assert get_context() is None and len(permission_module.get_backend().calls) == 1


@pytest.mark.parametrize("error,category", [
    (BackendHTTPError(401), "backend_auth"), (BackendHTTPError(403), "backend_auth"),
    (BackendHTTPError(404), "http"), (BackendProtocolError("Bearer secret"), "protocol"),
    (BackendError("secret", fault=Fault("transport", "permission_check", "rest")), "transport"),
    (RuntimeError("Bearer secret"), "internal"),
])
@pytest.mark.parametrize("factory", [require_any, require_all])
async def test_any_all_fault_denies_entire_real_permission(bot_event, monkeypatch, error, category, factory):
    bot, event = bot_event
    if factory is require_any and isinstance(error, BackendHTTPError) and error.status == 401:
        error.fault = Fault("backend_auth", "permission_check", "rest", status=401)
        monkeypatch.setattr(permission_module, "report_fault", lambda *a: (_ for _ in ()).throw(RuntimeError("sink")))
    backend = CheckBackend(["true", error])
    set_backend(backend)
    assert not await factory("x", "y")(bot, event)
    result = get_check_result()
    assert result.fault.category == category and result.fault.phase == "permission_check"
    assert dict(result.decision_results) == {"x": "true"}
    assert get_context() is None and len(backend.calls) == 2
    if isinstance(error, BackendHTTPError) and error.status == 401:
        assert result.fault is error.fault


@pytest.mark.parametrize("failure,category,phase", [
    ("backend", "not_initialized", "initialize"), ("resolver", "not_initialized", "initialize"),
    ("identity", "identity", "identity"), ("provider", "context", "context"),
    ("config", "configuration", "initialize"), ("timeout", "context", "context"),
])
async def test_prepare_fault_categories_before_any_check(bot_event, monkeypatch, failure, category, phase):
    bot, event = bot_event
    backend = CheckBackend(["true"])
    set_backend(backend)
    if failure == "backend":
        set_backend(None)
    elif failure == "resolver":
        set_resolver(None)
    elif failure == "identity":
        set_resolver(SimpleNamespace(resolve=AsyncMock(return_value=Identity("uuid:invalid", "onebot_v11"))))
    elif failure in {"provider", "timeout"}:
        class Provider:
            context_keys = {"tenant"}
            async def __call__(self, *args):
                if failure == "timeout":
                    await asyncio.sleep(1)
                raise ValueError("Bearer secret")
        register_context_provider(Provider())
        monkeypatch.setattr(permission_module, "get_plugin_config", lambda _: SimpleNamespace(oblp_context_timeout=.01))
    else:
        monkeypatch.setattr(permission_module, "get_plugin_config", lambda _: SimpleNamespace(oblp_context_timeout=False))
    assert not await check_permission(bot, event, "x")
    assert (get_check_result().fault.category, get_check_result().fault.phase) == (category, phase)
    assert not backend.calls and get_context() is None


async def test_real_matcher_diagnostic_handoff_isolation_and_native_or(bot_event):
    bot, event = bot_event
    seen = []
    class Backend(LuckPermsClient):
        def __init__(self):
            pass
        async def check(self, subject, key, opts):
            await asyncio.sleep(0)
            return PermissionDecision("true")
    set_backend(Backend())
    async def handler():
        seen.append((tuple(get_check_result().decision_results), get_context().query_options.contexts.to_dict()["group_id"]))
    first = NBMatcher.new(type_="message", rule=Rule(), permission=require("x"), handlers=[handler])
    second = NBMatcher.new(type_="message", rule=Rule(), permission=require("y"), handlers=[handler])
    try:
        await asyncio.gather(check_and_run_matcher(first, bot, event, {}),
                             check_and_run_matcher(second, bot, event, {}),
                             check_and_run_matcher(first, bot, make_event(2), {}))
        assert set(seen) == {(("x",), "1"), (("y",), "1"), (("x",), "2")}
        assert get_check_result() is None
        set_backend(CheckBackend(["true", "true"]))
        assert await (require("x") | require("y"))(bot, event)
        assert get_check_result() is None and get_context() is None
        async def native():
            return True
        set_backend(CheckBackend([BackendProtocolError("secret")]))
        assert await (Permission(native) | require("x"))(bot, event)
        assert get_check_result().fault.category == "protocol" and get_context() is None
        seen.clear()
        async def foreign():
            seen.append((get_check_result(), get_context()))
        third = NBMatcher.new(type_="message", rule=Rule(), permission=require("z"), handlers=[foreign])
        try:
            await third().run(bot, make_event(2), {})
            assert seen == [(None, None)]
        finally:
            third.destroy()
    finally:
        first.destroy()
        second.destroy()


async def test_real_permission_cancellation_clears_diagnostic(bot_event):
    bot, event = bot_event
    entered = asyncio.Event()
    class Slow(LuckPermsClient):
        def __init__(self):
            pass
        async def check(self, *args):
            entered.set()
            await asyncio.sleep(100)
    async def request():
        set_backend(CheckBackend(["true"]))
        permission = require("x")
        assert await permission(bot, event)
        set_backend(Slow())
        try:
            await permission(bot, event)
        except asyncio.CancelledError:
            assert get_check_result() is None and get_context() is None
            raise
    task = asyncio.create_task(request())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.fixture
def commands(monkeypatch, bot_event):
    names = "get_nodes add_nodes remove_nodes get_user create_user delete_user get_group create_group delete_group get_track create_track update_track delete_track check health push_update promote demote".split()
    client = SimpleNamespace(**{name: AsyncMock() for name in names})
    client.get_nodes.return_value = []
    client.get_user.return_value = {}
    client.get_group.return_value = {}
    client.get_track.return_value = {"groups": ["old"]}
    client.create_user.return_value = {"outcomes": ["CLEAN_INSERT"]}
    client.create_group.return_value = {}
    client.create_track.return_value = {}
    client.check.return_value = PermissionDecision("false")
    client.health.return_value = {"healthy": True}
    set_backend(CheckBackend(["true"] * 100))
    monkeypatch.setattr(admin, "get_backend", lambda: client)
    bot, event = bot_event
    matcher = SimpleNamespace(send=AsyncMock())
    trackers = []
    original = admin._Feedback
    def capture():
        obj = original()
        trackers.append(obj.tracker)
        return obj
    monkeypatch.setattr(admin, "_Feedback", capture)
    async def execute(text):
        return await admin._handler(bot, event, matcher, SimpleNamespace(extract_plain_text=lambda: text))
    execute.trackers = trackers
    return client, matcher, execute


@pytest.mark.parametrize("text,method,phase", [
    ("user 42 permission info", "get_nodes", "read"),
    ("group staff permission check x", "check", "permission_check"),
    ("user 42 parent info", "get_nodes", "read"),
    ("track staff info", "get_track", "read"), ("tree user 42", "get_nodes", "read"),
    ("info", "health", "health"),
])
async def test_full_handler_nested_read_fault_and_send_failure(commands, text, method, phase):
    client, matcher, execute = commands
    getattr(client, method).side_effect = BackendProtocolError("Bearer secret")
    result = await execute(text)
    assert result.outcome == "not_started" and not result.write_attempted
    assert result.fault.phase == phase and result.fault.category == "protocol"
    getattr(client, method).side_effect = None
    matcher.send.side_effect = ValueError("secret")
    result = await execute(text)
    assert result.outcome == "completed" and result.delivery == "failed"
    assert result.secondary[-1].phase == "send" and not result.write_attempted
    assert getattr(client, method).await_count == 2


@pytest.mark.parametrize("alias", ["identity", "whoami"])
async def test_identity_handler_failure_and_delivery(commands, alias):
    client, matcher, execute = commands
    set_resolver(SimpleNamespace(resolve=AsyncMock(side_effect=ValueError("secret"))))
    result = await execute(alias)
    assert result.outcome == "not_started" and result.fault.category == "identity"
    set_resolver(OneBotV11Resolver())
    matcher.send.side_effect = RuntimeError("secret")
    result = await execute(alias)
    assert result.outcome == "completed" and not result.write_attempted and result.delivery == "failed"
    assert not any(m.await_count for m in vars(client).values())


@pytest.mark.parametrize("text,method", [
    ("user 42 permission set x", "get_nodes"), ("user 42 permission unset x", "get_nodes"),
    ("user 42 parent set staff", "get_group"), ("group staff setweight 3", "get_nodes"),
    ("track staff append new", "get_track"), ("track staff set new", "get_group"),
    ("user 42 delete", "get_nodes"), ("user 42 promote staff", "get_track"),
    ("user 42 demote staff", "get_nodes"),
])
async def test_full_handler_preread_failure_no_write(commands, text, method):
    client, matcher, execute = commands
    getattr(client, method).side_effect = BackendHTTPError(404)
    result = await execute(text)
    assert result.outcome == "not_started" and not result.write_attempted
    assert result.fault.phase == "preread" and result.fault.status == 404
    for name in ("add_nodes", "remove_nodes", "delete_user", "promote", "demote", "update_track"):
        getattr(client, name).assert_not_awaited()


@pytest.mark.parametrize("step,status,selected,outcome", [
    ("remove_nodes", 400, True, "rejected"), ("remove_nodes", 401, True, "rejected"), ("remove_nodes", 403, True, "rejected"),
    ("remove_nodes", None, True, "unknown"), ("add_nodes", 403, True, "partial"),
    ("add_nodes", None, True, "unknown"), ("add_nodes", 401, False, "rejected"),
    ("add_nodes", None, False, "unknown"),
])
async def test_full_handler_replace_exact_outcomes(commands, step, status, selected, outcome):
    client, matcher, execute = commands
    client.get_nodes.return_value = [PermissionNode("x", type="permission")] if selected else []
    error = BackendHTTPError(status) if status else BackendError("secret", fault=Fault("transport", "read", "rest"))
    getattr(client, step).side_effect = error
    result = await execute("user 42 permission set x false")
    assert result.outcome == outcome and result.write_attempted
    assert result.fault.phase == ("remove" if step == "remove_nodes" else "add")
    assert result.fault.category == ("backend_auth" if status in (401, 403) else "http" if status else "transport")
    assert ("remove" in result.completed_steps) == (step == "add_nodes" and selected)
    assert client.remove_nodes.await_count == int(selected)
    assert client.add_nodes.await_count == int(step == "add_nodes")
    assert "secret" not in matcher.send.await_args.args[0]


@pytest.mark.parametrize("text,method", [("createuser 42", "create_user"), ("deleteuser 42", "delete_user"), ("sync 42", "push_update")])
@pytest.mark.parametrize("error", [RuntimeError("secret"), ValueError("secret")])
async def test_confirmed_write_send_cannot_repeat_or_reclassify(commands, text, method, error):
    client, matcher, execute = commands
    matcher.send.side_effect = error
    result = await execute(text)
    assert result.outcome == "completed" and result.write_attempted and result.delivery == "failed"
    assert result.fault is None and result.secondary[-1].phase == "send"
    getattr(client, method).assert_awaited_once()
    matcher.send.assert_awaited_once()


async def test_real_gate_denial_vs_fault_and_send_independent(commands):
    client, matcher, execute = commands
    for value, outcome, category in [("false", "rejected", "authorization"), ("undefined", "rejected", "authorization"), (BackendHTTPError(401), "not_started", "backend_auth")]:
        set_backend(CheckBackend([value]))
        matcher.send.side_effect = ValueError("secret")
        result = await execute("createuser 42")
        assert result.outcome == outcome and result.fault.category == category and result.delivery == "failed"
        assert not result.write_attempted
    client.create_user.assert_not_awaited()


@pytest.mark.parametrize("where", ["preread", "write", "send"])
async def test_full_handler_cancel_preserves_control_flow_and_boundaries(commands, where, monkeypatch):
    client, matcher, execute = commands
    trackers = execute.trackers
    if where == "preread":
        client.get_nodes.side_effect = asyncio.CancelledError()
    elif where == "write":
        client.add_nodes.side_effect = asyncio.CancelledError()
    else:
        matcher.send.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await execute("user 42 permission set x")
    tracker = trackers[0]
    if where == "preread":
        assert tracker.result.outcome == "not_started" and not tracker.write_attempted
        client.add_nodes.assert_not_awaited()
    elif where == "write":
        assert tracker.result.outcome == "unknown" and tracker.write_attempted
    else:
        assert tracker.result.outcome == "completed"
    assert client.add_nodes.await_count <= 1


async def test_actual_rest_post_check_stays_readonly(commands, monkeypatch):
    client, matcher, execute = commands
    rest = LuckPermsClient("http://127.0.0.1:1")
    request = AsyncMock(side_effect=BackendHTTPError(403))
    monkeypatch.setattr(rest, "_request", request)
    client.check = rest.check
    result = await execute("group staff permission check x")
    assert request.await_args.args[0] == "POST"
    assert result.outcome == "not_started" and not result.write_attempted
    assert result.fault.phase == "permission_check" and result.fault.category == "backend_auth"


@pytest.mark.parametrize("text", ["user 42 permission set GROUP.admin", "group _oblp_builtin_envsuperusers delete", "user 42 parent add _oblp_builtin_envsuperusers"])
async def test_handler_safety_restrictions_never_write(commands, text):
    client, matcher, execute = commands
    result = await execute(text)
    assert result.outcome == "not_started" and not result.write_attempted
    client.add_nodes.assert_not_awaited()
    client.remove_nodes.assert_not_awaited()
    client.delete_group.assert_not_awaited()


async def test_malicious_exception_never_formatted(commands, monkeypatch):
    class Malicious(BackendError):
        def __str__(self):
            raise AssertionError("exception formatted")
        def __repr__(self):
            raise AssertionError("exception repr")
    client, matcher, execute = commands
    client.get_nodes.side_effect = Malicious("Bearer secret", fault=Fault("protocol", "read", "rest"))
    logs = []
    monkeypatch.setattr(admin, "report_fault", lambda fault, result=None: logs.append((fault, result)))
    result = await execute("user 42 permission set x")
    assert result.outcome == "not_started" and result.fault.category == "protocol"
    assert logs and all(isinstance(f, Fault) for f, _ in logs)
    assert "Bearer" not in matcher.send.await_args.args[0]


@pytest.mark.parametrize("stage", ["gate", "preread", "partial", "unknown", "send", "send_cancel", "render"])
async def test_full_handler_report_failure_preserves_business(commands, monkeypatch, stage):
    log_error = RuntimeError("report sink")
    from nonebot_plugin_onebot_luckperms import message
    client, matcher, execute = commands
    reports = []
    def broken(*args, **kwargs):
        reports.append(args)
        raise log_error
    monkeypatch.setattr(message.logger, "warning", broken)
    fault = Fault("backend_auth", "read", "rest", status=403)
    expected = "completed"
    if stage == "gate":
        fault = Fault("backend_auth", "permission_check", "rest", status=401)
        set_backend(CheckBackend([BackendHTTPError(401, fault=fault)]))
        expected = "not_started"
    elif stage == "preread":
        client.get_nodes.side_effect = BackendHTTPError(403, fault=fault)
        expected = "not_started"
    elif stage in {"partial", "unknown"}:
        client.get_nodes.return_value = [PermissionNode("x", type="permission")]
        if stage == "unknown":
            fault = Fault("transport", "add", "rest")
            client.add_nodes.side_effect = BackendError("business error", fault=fault)
        else:
            client.add_nodes.side_effect = BackendHTTPError(403, fault=fault)
        expected = stage
    elif stage in {"send", "send_cancel"}:
        matcher.send.side_effect = ValueError("delivery") if stage == "send" else asyncio.CancelledError("original send cancel")
    else:
        monkeypatch.setattr(admin, "_dump", lambda _: (_ for _ in ()).throw(ValueError("render")))
    trackers = execute.trackers
    text = "createuser 42" if stage == "render" else "user 42 permission set x"
    if stage == "send_cancel":
        with pytest.raises(asyncio.CancelledError, match="original send cancel"):
            await execute(text)
        result = trackers[0].result
    else:
        result = await execute(text)
    assert result.outcome == expected and reports
    if stage in {"gate", "preread", "partial", "unknown"}:
        assert result.fault.category == fault.category
        assert result.fault.status == fault.status
        assert result.fault.source == fault.source
        assert result.fault.phase == {"gate": "permission_check", "preread": "preread", "partial": "add", "unknown": "add"}[stage]
        assert result.delivery == "sent"
    else:
        assert result.fault is None
        assert result.secondary[-1].phase == ("message_load" if stage == "render" else "send")
    assert client.remove_nodes.await_count == int(stage in {"partial", "unknown"})
    # createuser now also records the two identity meta nodes, so "render"
    # crosses the add boundary too; only gate/preread never reach a write.
    assert client.add_nodes.await_count == int(stage not in {"gate", "preread"})
    assert client.create_user.await_count == int(stage == "render")
    assert matcher.send.await_count == 1


@pytest.mark.parametrize("log_error", [RuntimeError("sink"), ValueError("sink")])
async def test_report_logger_exception_preserves_primary(commands, monkeypatch, log_error):
    client, matcher, execute = commands
    fault = Fault("protocol", "preread", "rest")
    client.get_nodes.side_effect = BackendProtocolError("original", fault=fault)
    from nonebot_plugin_onebot_luckperms import message
    def broken(*args, **kwargs):
        raise log_error
    monkeypatch.setattr(message.logger, "warning", broken)
    result = await execute("user 42 permission set x")
    assert result.fault == fault and result.outcome == "not_started"
    client.get_nodes.assert_awaited_once()
    client.add_nodes.assert_not_awaited()


async def test_diagnostic_cancel_not_silenced(bot_event, monkeypatch):
    bot, event = bot_event
    backend = CheckBackend([BackendHTTPError(401)])
    set_backend(backend)
    def cancelled(*args):
        raise asyncio.CancelledError("diagnostic cancel")
    monkeypatch.setattr(permission_module, "report_fault", cancelled)
    with pytest.raises(asyncio.CancelledError, match="diagnostic cancel"):
        await check_permission(bot, event, "x")
    assert len(backend.calls) == 1


TRACK_STATUSES = [(action, status, success) for action, statuses in (
    ("promote", ("success", "added_to_first_group", "end_of_track", "malformed_track", "ambiguous_call", "undefined_failure")),
    ("demote", ("success", "removed_from_first_group", "not_on_track", "malformed_track", "ambiguous_call", "undefined_failure")),
) for status in statuses for success in (False, True)]


@pytest.mark.parametrize("action,status,success,send_error", [
    (*case, None) for case in TRACK_STATUSES
] + [
    ("promote", "malformed_track", False, RuntimeError("delivery")),
    ("demote", "ambiguous_call", False, ValueError("delivery")),
])
async def test_real_track_entry_status_semantics_and_delivery(commands, monkeypatch, action, status, success, send_error):
    client, matcher, execute = commands
    rest = LuckPermsClient("http://127.0.0.1:1")
    response = {"success": success, "status": status, "groupFrom": "old", "groupTo": "new"}
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(rest, "_request", request)
    setattr(client, action, getattr(rest, action))
    matcher.send.side_effect = send_error
    result = await execute(f"user 42 {action} staff")
    good_success = status in {"success", "added_to_first_group", "removed_from_first_group"}
    if success != good_success:
        outcome, category = "unknown", "protocol"
    elif status == "undefined_failure":
        outcome, category = "unknown", "internal"
    elif status in {"malformed_track", "ambiguous_call"}:
        outcome, category = "rejected", None
    else:
        outcome, category = "completed", None
    assert result.outcome == outcome and result.write_attempted is True
    if category is None:
        assert result.fault is None
    else:
        assert result.fault == Fault(category, "write", "command")
    assert result.completed_steps == (("preread", "preread", "write") if outcome == "completed" else ("preread", "preread"))
    assert result.delivery == ("sent" if send_error is None else "failed")
    assert result.secondary == (() if send_error is None else (Fault("internal", "send", "command"),))
    request.assert_awaited_once()
    assert request.await_args.args[0] == "POST" and request.await_args.args[1].endswith("/" + action)
    client.get_nodes.assert_awaited_once()
    client.get_track.assert_awaited_once()
    client.add_nodes.assert_not_awaited()
    client.remove_nodes.assert_not_awaited()
    matcher.send.assert_awaited_once()
    text = matcher.send.await_args.args[0]
    # The official result is rendered verbatim; the surrounding header is copy.
    assert admin._dump(response) in text
    assert result.fault is None or result.fault.category != "authorization"
