"""Fake bridge tests verify local coordination, NOT Java/editor semantics."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_onebot_luckperms.adapter.context import LPContext
from nonebot_plugin_onebot_luckperms.adapter.identity import Identity, subject_uuid
from nonebot_plugin_onebot_luckperms.backend.models import ContextSet, QueryOptions
from nonebot_plugin_onebot_luckperms.commands.editor import handle_apply, handle_editor
from nonebot_plugin_onebot_luckperms.editor import sessions
from nonebot_plugin_onebot_luckperms.editor.bridge import BridgeHTTPError


@pytest.fixture
def harness(monkeypatch):
    bot, event = SimpleNamespace(self_id="bot42"), object()
    identity = Identity("42", "onebot_v11", "7", "admin")
    ctx = LPContext(subject_uuid(identity), identity, QueryOptions(contexts=ContextSet.from_dict({"role": "admin", "bot_id": "bot42"})))
    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(sessions.permission_adapter, "check_permission", gate)
    context = [ctx]
    def current_context():
        ctx = context[0]
        if ctx is None:
            return None
        return LPContext(ctx.subject_id, ctx.identity, ctx.query_options,
                         matched_node=gate.await_args.args[2])
    monkeypatch.setattr(sessions.context_adapter, "get_context", current_context)
    bridge = SimpleNamespace(create_session=AsyncMock(), apply=AsyncMock(), close=AsyncMock())
    bridge.create_session.return_value = {"sessionId": "abc123", "url": "https://luckperms.net/editor/abc123", "expiresAt": int(time.time()) + 300, "scope": {"type": "global"}}
    bridge.apply.return_value = {"status": "applied", "sessionId": "abc123", "changes": 1}
    manager = sessions.EditorSessionManager(bridge)
    return manager, bridge, gate, context, bot, event


async def opened(h):
    manager, _, _, _, bot, event = h
    assert "https://luckperms.net/editor/abc123" in await manager.open(bot, event, {"type": "global"})


async def test_open_exact_fresh_binding_and_known_registry(harness, monkeypatch):
    manager, bridge, gate, contexts, bot, event = harness
    monkeypatch.setattr(sessions.NodeRegistry, "list_all", lambda: [{"key": "example.node"}])
    await opened(harness)
    gate.assert_awaited_once_with(bot, event, "luckperms.editor")
    ctx = contexts[0]
    bridge.create_session.assert_awaited_once_with(ctx.subject_id, "bot42", ctx.query_options.contexts, {"type": "global"}, known_permissions=("example.node",))
    message = await manager.open(bot, event, {"type": "global"})
    # Same server ID cannot overwrite a stored binding.
    assert "失败" in message
    assert manager._sessions["abc123"].state == "ready"


@pytest.mark.parametrize("operation", ["open", "apply"])
async def test_denied_zero_bridge(harness, operation):
    manager, bridge, gate, _, bot, event = harness
    gate.return_value = False
    msg = await (manager.open(bot, event, {"type": "global"}) if operation == "open" else manager.apply(bot, event, "ABC"))
    assert "权限" in msg
    bridge.create_session.assert_not_awaited()
    bridge.apply.assert_not_awaited()


@pytest.mark.parametrize("problem", ["absent", "identity", "non_contextual", "gate_exception"])
async def test_context_fail_closed(harness, problem):
    manager, bridge, gate, contexts, bot, event = harness
    ctx = contexts[0]
    if problem == "absent":
        contexts[0] = None
    elif problem == "identity":
        contexts[0] = LPContext(ctx.subject_id, Identity("99", "onebot_v11"), ctx.query_options)
    elif problem == "non_contextual":
        contexts[0] = LPContext(ctx.subject_id, ctx.identity, QueryOptions(mode="non_contextual"))
    else:
        gate.side_effect = RuntimeError("SECRET")
    assert "权限" in await manager.open(bot, event, {"type": "global"})
    bridge.create_session.assert_not_awaited()


@pytest.mark.parametrize("code", ["", "https://example/code", "a-b", "abc\n", "a b", "汉字", "a" * 129, None])
async def test_bad_code_zero_write(harness, code):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    assert "代码" in await manager.apply(bot, event, code)
    bridge.apply.assert_not_awaited()


async def test_unknown_and_foreign_session_zero_write(harness):
    manager, bridge, _, contexts, bot, event = harness
    assert "未找到" in await manager.apply(bot, event, "ABC")
    await opened(harness)
    assert "未找到" in await manager.apply(bot, event, "ABC", session_id="other")
    bot.self_id = "otherbot"
    assert "未找到" in await manager.apply(bot, event, "ABC")
    bot.self_id = "bot42"
    identity = Identity("99", "onebot_v11")
    contexts[0] = LPContext(subject_uuid(identity), identity, QueryOptions())
    assert "未找到" in await manager.apply(bot, event, "ABC", session_id="abc123")
    bridge.apply.assert_not_awaited()


async def test_expiry_zero_write(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    manager._sessions["abc123"].expires_at = int(time.time()) - 1
    assert "过期" in await manager.apply(bot, event, "ABC")
    bridge.apply.assert_not_awaited()


@pytest.mark.parametrize("status,feedback,state", [("applied", "已应用", "completed"), ("no_changes", "没有", "completed"), ("partial", "部分", "completed"), ("unknown", "未知", "unknown")])
async def test_outcomes_terminal_no_replay(harness, status, feedback, state):
    manager, bridge, gate, contexts, bot, event = harness
    await opened(harness)
    # Re-read contexts on apply (do not send creation-time context).
    ctx = contexts[0]
    contexts[0] = LPContext(ctx.subject_id, ctx.identity, QueryOptions(contexts=ContextSet.from_dict({"server": "new"})))
    bridge.apply.return_value = {"status": status, "sessionId": "abc123"}
    assert feedback in await manager.apply(bot, event, "NEWcode")
    assert manager._sessions["abc123"].state == state
    bridge.apply.assert_awaited_once_with("abc123", "NEWcode", ctx.subject_id, "bot42", contexts[0].query_options.contexts)
    await manager.apply(bot, event, "NEWcode")
    assert bridge.apply.await_count == 1
    assert gate.await_args.args == (bot, event, "luckperms.applyedits")


@pytest.mark.parametrize("failure", [TimeoutError("SECRET"), RuntimeError("SECRET"), BridgeHTTPError(503)])
async def test_ambiguous_failure_unknown_no_retry(harness, failure):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.apply.side_effect = failure
    message = await manager.apply(bot, event, "ABC")
    assert "未知" in message and "SECRET" not in message
    await manager.apply(bot, event, "ABC")
    assert bridge.apply.await_count == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 410, 413])
async def test_documented_rejection_failed(harness, status):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.apply.side_effect = BridgeHTTPError(status)
    assert "拒绝" in await manager.apply(bot, event, "ABC")
    assert manager._sessions["abc123"].state == "failed"


async def test_concurrent_apply_and_cancel_unknown(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    entered, release = asyncio.Event(), asyncio.Event()
    async def pending(*args):
        entered.set()
        await release.wait()
        return {"status": "applied", "sessionId": "abc123"}
    bridge.apply.side_effect = pending
    task = asyncio.create_task(manager.apply(bot, event, "ABC"))
    await entered.wait()
    assert "正在应用" in await manager.apply(bot, event, "ABC")
    assert "正在应用" in await manager.open(bot, event, {"type": "global"})
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert manager._sessions["abc123"].state == "unknown"
    assert "未知" in await manager.apply(bot, event, "ABC")
    assert bridge.apply.await_count == 1


async def test_supersede_only_after_success(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.create_session.side_effect = RuntimeError("SECRET")
    assert "失败" in await manager.open(bot, event, {"type": "global"})
    assert manager._current[next(iter(manager._current))] == "abc123"
    bridge.create_session.side_effect = None
    bridge.create_session.return_value = {"sessionId": "second", "url": "https://luckperms.net/editor/second", "expiresAt": int(time.time()) + 300, "scope": {"type": "group", "id": "staff"}}
    assert "second" in await manager.open(bot, event, {"type": "group", "id": "staff"})
    assert "abc123" not in manager._sessions
    assert "未找到" in await manager.apply(bot, event, "ABC", session_id="abc123")
    bridge.apply.assert_not_awaited()


@pytest.mark.parametrize("field,value", [("expiresAt", 1), ("expiresAt", True), ("scope", {"type": "user"}), ("url", "https://evil.test/SECRET"), ("sessionId", "bad/key")])
async def test_invalid_create_response_no_link(harness, field, value):
    manager, bridge, _, _, bot, event = harness
    bridge.create_session.return_value[field] = value
    message = await manager.open(bot, event, {"type": "global"})
    assert "失败" in message and "SECRET" not in message
    assert not manager._sessions


async def test_wrong_apply_session_unknown(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.apply.return_value = {"status": "applied", "sessionId": "other"}
    assert "未知" in await manager.apply(bot, event, "ABC")


async def test_capacity_and_expired_cleanup(harness):
    _, bridge, _, contexts, bot, event = harness
    manager = sessions.EditorSessionManager(bridge, max_sessions=1)
    await manager.open(bot, event, {"type": "global"})
    identity = Identity("99", "onebot_v11")
    contexts[0] = LPContext(subject_uuid(identity), identity, QueryOptions())
    assert "上限" in await manager.open(bot, event, {"type": "global"})
    assert bridge.create_session.await_count == 1
    manager._sessions["abc123"].expires_at = 1
    assert "链接" in await manager.open(bot, event, {"type": "global"})


async def test_explicit_singleton_and_close(harness):
    manager, bridge, _, _, bot, event = harness
    original = sessions.get_editor_manager()
    try:
        sessions.set_editor_manager(None)
        assert sessions.get_editor_manager() is None
        sessions.set_editor_manager(manager)
        assert sessions.get_editor_manager() is manager
        with pytest.raises(TypeError):
            sessions.set_editor_manager(bridge)
        await manager.close()
        bridge.close.assert_awaited_once()
        assert "未启用" in await manager.open(bot, event, {"type": "global"})
    finally:
        sessions.set_editor_manager(original)


async def test_handlers_privacy_and_send_failure_does_not_reapply(harness):
    manager, bridge, _, _, bot, event = harness
    matcher = SimpleNamespace(send=AsyncMock())
    await handle_editor(bot, event, matcher, manager, {"type": "global"})
    message = matcher.send.await_args.args[0]
    assert "仅供本次发起者" in message and "并非私聊" in message
    assert sessions.subject_uuid(harness[3][0].identity) not in message
    matcher.send.side_effect = RuntimeError("chat failed")
    with pytest.raises(RuntimeError):
        await handle_apply(bot, event, matcher, manager, "ABC")
    assert manager._sessions["abc123"].state == "completed"
    assert bridge.apply.await_count == 1


async def test_stale_permission_snapshot_rejected(harness, monkeypatch):
    manager, bridge, _, contexts, bot, event = harness
    ctx = contexts[0]
    monkeypatch.setattr(sessions.context_adapter, "get_context", lambda: LPContext(
        ctx.subject_id, ctx.identity, ctx.query_options, matched_node="luckperms.help"))
    assert "权限" in await manager.open(bot, event, {"type": "global"})
    bridge.create_session.assert_not_awaited()


async def test_cancel_during_permission_does_not_consume_session(harness):
    manager, bridge, gate, _, bot, event = harness
    await opened(harness)
    gate.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await manager.apply(bot, event, "ABC")
    assert manager._sessions["abc123"].state == "ready"
    bridge.apply.assert_not_awaited()


async def test_cancel_open_preserves_current_session(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.create_session.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await manager.open(bot, event, {"type": "global"})
    assert manager._sessions["abc123"].state == "ready"


@pytest.mark.parametrize("scope", [{"type": "global"}, {"type": "group", "id": "staff"},
                                  {"type": "user", "id": "786830e2-886e-5f2e-9df4-733b80d15043"}])
async def test_scope_forwarded_unchanged(harness, scope):
    manager, bridge, _, _, bot, event = harness
    bridge.create_session.return_value["scope"] = scope
    assert "链接" in await manager.open(bot, event, scope)
    assert bridge.create_session.await_args.args[3] == scope


async def test_unconfigured_handlers():
    matcher = SimpleNamespace(send=AsyncMock())
    await handle_editor(None, None, matcher, None, {"type": "global"})
    await handle_apply(None, None, matcher, None, "ABC")
    assert all("未启用" in call.args[0] for call in matcher.send.await_args_list)
