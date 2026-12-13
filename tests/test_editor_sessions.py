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
from nonebot_plugin_onebot_luckperms.faults import OperationResult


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


def reason(manager):
    """Structured local cause of the last operation; replaces matching chat copy."""
    result = manager.get_result()
    assert result is not None and result.fault is not None
    return result.fault.reason


def fault_category(manager):
    result = manager.get_result()
    assert result is not None and result.fault is not None
    return result.fault.category


async def test_open_exact_fresh_binding_and_known_registry(harness, monkeypatch):
    manager, bridge, gate, contexts, bot, event = harness
    monkeypatch.setattr(sessions.NodeRegistry, "list_all", lambda: [{"key": "example.node"}])
    await opened(harness)
    gate.assert_awaited_once_with(bot, event, "luckperms.editor")
    ctx = contexts[0]
    called = bridge.create_session.await_args
    # The hint payload is derived from the transport, so assert the contract
    # arguments exactly and only that hints travel at all.
    assert called.args == (ctx.subject_id, "bot42", ctx.query_options.contexts, {"type": "global"})
    assert called.kwargs["known_permissions"] == ("example.node",)
    assert isinstance(called.kwargs["context_hints"], dict)
    message = await manager.open(bot, event, {"type": "global"})
    # Same server ID cannot overwrite a stored binding.
    assert fault_category(manager) == "protocol"
    assert manager._sessions["abc123"].state == "ready"


@pytest.mark.parametrize("operation", ["open", "apply"])
async def test_denied_zero_bridge(harness, operation):
    manager, bridge, gate, _, bot, event = harness
    gate.return_value = False
    await (manager.open(bot, event, {"type": "global"}) if operation == "open" else manager.apply(bot, event, "ABC"))
    assert manager.get_result().outcome == "rejected"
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
    feedback = await manager.open(bot, event, {"type": "global"})
    assert feedback and "SECRET" not in feedback
    assert manager.get_result().outcome == "not_started"
    bridge.create_session.assert_not_awaited()


@pytest.mark.parametrize("code", ["", "https://example/code", "a-b", "abc\n", "a b", "汉字", "a" * 129, None])
async def test_bad_code_zero_write(harness, code):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    await manager.apply(bot, event, code)
    assert reason(manager) == "argument_invalid"
    bridge.apply.assert_not_awaited()


async def test_unknown_and_foreign_session_zero_write(harness):
    manager, bridge, _, contexts, bot, event = harness
    await manager.apply(bot, event, "ABC")
    assert reason(manager) == "session_missing"
    await opened(harness)
    await manager.apply(bot, event, "ABC", session_id="other")
    assert reason(manager) == "session_missing"
    bot.self_id = "otherbot"
    await manager.apply(bot, event, "ABC")
    assert reason(manager) == "session_missing"
    bot.self_id = "bot42"
    identity = Identity("99", "onebot_v11")
    contexts[0] = LPContext(subject_uuid(identity), identity, QueryOptions())
    await manager.apply(bot, event, "ABC", session_id="abc123")
    assert reason(manager) == "session_missing"
    bridge.apply.assert_not_awaited()


async def test_expiry_zero_write(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    manager._sessions["abc123"].expires_at = int(time.time()) - 1
    await manager.apply(bot, event, "ABC")
    assert reason(manager) == "session_expired"
    bridge.apply.assert_not_awaited()


@pytest.mark.parametrize("status,state", [("applied", "completed"), ("no_changes", "completed"), ("partial", "completed"), ("unknown", "unknown")])
async def test_outcomes_terminal_no_replay(harness, status, state):
    manager, bridge, gate, contexts, bot, event = harness
    await opened(harness)
    # Re-read contexts on apply (do not send creation-time context).
    ctx = contexts[0]
    contexts[0] = LPContext(ctx.subject_id, ctx.identity, QueryOptions(contexts=ContextSet.from_dict({"server": "new"})))
    bridge.apply.return_value = {"status": status, "sessionId": "abc123"}
    await manager.apply(bot, event, "NEWcode")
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
    assert message and "SECRET" not in message
    assert manager.get_result().outcome == "unknown"
    await manager.apply(bot, event, "ABC")
    assert bridge.apply.await_count == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 410, 413])
async def test_bare_http_status_is_not_no_write_proof(harness, status):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.apply.side_effect = BridgeHTTPError(status)
    await manager.apply(bot, event, "ABC")
    assert manager._sessions["abc123"].state == "unknown"
    assert manager.get_result().outcome == "unknown"
    assert manager.get_result().fault.status == status
    await manager.apply(bot, event, "ABC")
    assert bridge.apply.await_count == 1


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
    await manager.apply(bot, event, "ABC")
    assert reason(manager) == "session_applying"
    await manager.open(bot, event, {"type": "global"})
    assert reason(manager) == "session_applying"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert manager._sessions["abc123"].state == "unknown"
    await manager.apply(bot, event, "ABC")
    assert manager.get_result().outcome == "unknown"
    assert bridge.apply.await_count == 1


async def test_supersede_only_after_success(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.create_session.side_effect = RuntimeError("SECRET")
    message = await manager.open(bot, event, {"type": "global"})
    assert message and "SECRET" not in message
    assert manager.get_result().outcome == "unknown"
    assert manager._current[next(iter(manager._current))] == "abc123"
    bridge.create_session.side_effect = None
    bridge.create_session.return_value = {"sessionId": "second", "url": "https://luckperms.net/editor/second", "expiresAt": int(time.time()) + 300, "scope": {"type": "group", "id": "staff"}}
    assert "second" in await manager.open(bot, event, {"type": "group", "id": "staff"})
    assert "abc123" not in manager._sessions
    await manager.apply(bot, event, "ABC", session_id="abc123")
    assert reason(manager) == "session_missing"
    bridge.apply.assert_not_awaited()


@pytest.mark.parametrize("field,value", [("expiresAt", 1), ("expiresAt", True), ("scope", {"type": "user"}), ("url", "https://evil.test/SECRET"), ("sessionId", "bad/key")])
async def test_invalid_create_response_no_link(harness, field, value):
    manager, bridge, _, _, bot, event = harness
    bridge.create_session.return_value[field] = value
    message = await manager.open(bot, event, {"type": "global"})
    assert message and "SECRET" not in message
    assert manager.get_result().fault.category == "protocol"
    assert not manager._sessions


async def test_wrong_apply_session_unknown(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.apply.return_value = {"status": "applied", "sessionId": "other"}
    await manager.apply(bot, event, "ABC")
    assert manager.get_result().outcome == "unknown"


async def test_capacity_and_expired_cleanup(harness):
    _, bridge, _, contexts, bot, event = harness
    manager = sessions.EditorSessionManager(bridge, max_sessions=1)
    await manager.open(bot, event, {"type": "global"})
    identity = Identity("99", "onebot_v11")
    contexts[0] = LPContext(subject_uuid(identity), identity, QueryOptions())
    await manager.open(bot, event, {"type": "global"})
    assert reason(manager) == "session_limit"
    assert bridge.create_session.await_count == 1
    manager._sessions["abc123"].expires_at = 1
    await manager.open(bot, event, {"type": "global"})
    assert manager.get_result().outcome == "completed"
    assert bridge.create_session.await_count == 2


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
        await manager.open(bot, event, {"type": "global"})
        assert reason(manager) == "service_unavailable"
    finally:
        sessions.set_editor_manager(original)


async def test_handlers_privacy_and_send_failure_does_not_reapply(harness):
    manager, bridge, _, _, bot, event = harness
    matcher = SimpleNamespace(send=AsyncMock())
    await handle_editor(bot, event, matcher, manager, {"type": "global"})
    message = matcher.send.await_args.args[0]
    assert "luckperms.net/editor/abc123" in message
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
    await manager.open(bot, event, {"type": "global"})
    assert fault_category(manager) == "context"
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
    await manager.open(bot, event, scope)
    assert manager.get_result().outcome == "completed"
    assert bridge.create_session.await_args.args[3] == scope


async def test_unconfigured_handlers():
    matcher = SimpleNamespace(send=AsyncMock())
    await handle_editor(None, None, matcher, None, {"type": "global"})
    await handle_apply(None, None, matcher, None, "ABC")
    assert matcher.send.await_count == 2


async def realtime_open(harness, events=None):
    manager, bridge, _, contexts, bot, event = harness
    bridge.create_session.return_value['realtime'] = True
    bridge.events = AsyncMock(return_value={'sessionId': 'abc123', 'currentSessionId': 'abc123',
                                           'expiresAt': int(time.time()) + 300, 'events': events or []})
    bridge.trust = AsyncMock(return_value={'sessionId': 'abc123', 'status': 'trusted'})
    bot.send = AsyncMock()
    manager._poll_interval = 0.001
    await opened(harness)
    return manager, bridge, bot, event


async def test_manual_v1_never_starts_listener(harness):
    manager, _, _, _, _, _ = harness
    await opened(harness)
    assert manager._poll_interval == 2.0
    assert not manager._listeners and not manager._listener_tasks


async def test_trust_fresh_central_binding_and_no_nonce_echo(harness):
    manager, bridge, bot, event = await realtime_open(harness)
    try:
        message = await manager.trust(bot, event, 'cafe-0123')
        assert message and 'cafe-0123' not in message
        assert manager.get_result().outcome == "completed"
        ctx = harness[3][0]
        harness[2].assert_awaited_with(bot, event, 'luckperms.trusteditor')
        bridge.trust.assert_awaited_once_with('abc123', 'cafe-0123', ctx.subject_id, 'bot42', ctx.query_options.contexts)
        harness[2].return_value = False
        await manager.trust(bot, event, 'cafe-0123')
        assert manager.get_result().outcome == "rejected"
        assert bridge.trust.await_count == 1
    finally:
        await manager.close()


async def test_trust_foreign_bot_and_terminal_do_not_send(harness):
    manager, bridge, bot, event = await realtime_open(harness)
    try:
        for invalid in ('bad/code', 'Nonce123', 'ABCD-0123', 'abcd-012g', 'abcd0123', 'abcd-0123\n'):
            await manager.trust(bot, event, invalid)
            assert reason(manager) == "argument_invalid"
        bot.self_id = 'other'
        await manager.trust(bot, event, 'abcd-0123')
        assert reason(manager) == "session_missing"
        bot.self_id = 'bot42'
        manager._sessions['abc123'].state = 'unknown'
        await manager.trust(bot, event, 'abcd-0123')
        assert reason(manager) == "session_terminal"
        bridge.trust.assert_not_awaited()
    finally:
        await manager.close()


async def test_realtime_poll_fixed_context_followup_and_send_failure(harness):
    manager, bridge, bot, event = await realtime_open(harness)
    original_ctx = harness[3][0]
    expiry = int(time.time()) + 400
    polled = asyncio.Event()
    async def events(session_id, owner, bot_id, contexts):
        assert contexts == original_ctx.query_options.contexts
        if session_id == 'abc123':
            return {'sessionId': session_id, 'currentSessionId': 'next123', 'expiresAt': expiry,
                    'events': [{'type': 'trust_required', 'nonce': 'abcd-0123', 'browser': '\nChrome\u202e', 'expiresAt': expiry},
                               {'type': 'connected', 'expiresAt': expiry},
                               {'type': 'applied', 'newSessionId': 'next123', 'expiresAt': expiry, 'changes': 1}]}
        polled.set()
        return {'sessionId': session_id, 'currentSessionId': session_id, 'expiresAt': expiry, 'events': []}
    bridge.events.side_effect = events
    bot.send.side_effect = RuntimeError('CHATSECRET')
    ctx = harness[3][0]
    harness[3][0] = LPContext(ctx.subject_id, ctx.identity, QueryOptions(contexts=ContextSet.from_dict({'server': 'new'})))
    try:
        await asyncio.wait_for(polled.wait(), 1)
        assert 'abc123' not in manager._sessions
        session = manager._sessions['next123']
        assert session.generation == 1 and session.expires_at == expiry and session.state == 'ready'
        assert all(call.args == (bot, event, 'luckperms.editor') for call in harness[2].await_args_list)
        assert bot.send.await_args_list[0].args[0] is event
        assert '\u202e' not in bot.send.await_args_list[0].args[1]
        assert 'trusteditor abcd-0123' in bot.send.await_args_list[0].args[1]
        assert len(manager._listeners) == 1
    finally:
        await manager.close()
    assert not manager._listener_tasks and not manager._listeners


@pytest.mark.parametrize('kind,state', [('partial', 'completed'), ('unknown', 'unknown'),
                                      ('rejected', 'failed'), ('followup_failed', 'completed')])
async def test_realtime_terminal_results_never_allow_replay(harness, kind, state):
    manager, bridge, bot, event = await realtime_open(harness, [{'type': kind}])
    task = next(iter(manager._listeners.values()))
    try:
        await asyncio.wait_for(task, 1)
        assert manager._sessions['abc123'].state == state
        await manager.apply(bot, event, 'Code')
        bridge.apply.assert_not_awaited()
    finally:
        await manager.close()


async def test_poll_revocation_stops_before_bridge(harness):
    manager, bridge, bot, event = await realtime_open(harness)
    harness[2].return_value = False
    try:
        await asyncio.wait_for(next(iter(manager._listeners.values())), 1)
        bridge.events.assert_not_awaited()
    finally:
        await manager.close()


async def test_supersede_and_shutdown_await_cancel_cleanup_before_bridge_close(harness):
    manager, bridge, bot, event = await realtime_open(harness)
    entered, cleaned = asyncio.Event(), asyncio.Event()
    async def pending(*args):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaned.set()
    bridge.events.side_effect = pending
    await asyncio.wait_for(entered.wait(), 1)
    old = next(iter(manager._listeners.values()))
    bridge.create_session.return_value = {**bridge.create_session.return_value,
        'sessionId': 'next123', 'url': 'https://luckperms.net/editor/next123'}
    assert 'next123' in await asyncio.wait_for(manager.open(bot, event, {'type': 'global'}), 1)
    assert len(manager._listeners) == 1
    async def close():
        assert cleaned.is_set() and old.done()
    bridge.close.side_effect = close
    await asyncio.wait_for(manager.close(), 1)
    assert not manager._listener_tasks


async def test_forged_current_session_event_cannot_rebind(harness):
    manager, bridge, bot, event = await realtime_open(harness)
    bridge.events.return_value['currentSessionId'] = 'Foreign'
    try:
        await asyncio.wait_for(next(iter(manager._listeners.values())), 1)
        assert 'Foreign' not in manager._sessions
        assert manager._current[next(iter(manager._current))] == 'abc123'
        assert manager._sessions['abc123'].state == 'failed'
    finally:
        await manager.close()


async def test_manual_success_listener_still_advances_generation(harness):
    manager, bridge, bot, event = await realtime_open(harness)
    expiry = int(time.time()) + 350
    advanced = asyncio.Event()
    async def events(session_id, *args):
        if session_id == 'abc123':
            return {'sessionId': session_id, 'currentSessionId': 'next123', 'expiresAt': expiry,
                    'events': [{'type': 'applied', 'newSessionId': 'next123', 'expiresAt': expiry}]}
        advanced.set()
        return {'sessionId': session_id, 'currentSessionId': session_id, 'expiresAt': expiry, 'events': []}
    bridge.events.side_effect = events
    try:
        await manager.apply(bot, event, 'ManualCode')
        assert manager.get_result().outcome == 'completed'
        assert manager._sessions['abc123'].state == 'completed'
        await asyncio.wait_for(advanced.wait(), 1)
        assert manager._sessions['next123'].state == 'ready'
        assert manager._sessions['next123'].generation == 1
        assert manager._sessions['next123'].expires_at == expiry
        assert 'abc123' not in manager._sessions
    finally:
        await manager.close()


async def test_manual_partial_never_reopened_by_queued_followup(harness):
    manager, bridge, bot, event = await realtime_open(harness)
    bridge.apply.return_value['status'] = 'partial'
    try:
        await manager.apply(bot, event, 'ManualCode')
        assert manager.get_result().outcome == 'partial'
        await asyncio.wait_for(next(iter(manager._listeners.values())), 1)
        bridge.events.assert_not_awaited()
        assert manager._sessions['abc123'].result.outcome == 'partial'
    finally:
        await manager.close()


async def test_force_applies_without_consulting_any_session(harness):
    manager, bridge, gate, contexts, bot, event = harness
    await opened(harness)
    try:
        session = manager._sessions['abc123']
        # --force never reads the session: closed, uncertain and completed alike.
        # Repeating a write is the operator's risk, not this layer's decision.
        for state, result in (('failed', None), ('unknown', None),
                              ('completed', OperationResult('completed', True))):
            bridge.apply.reset_mock()
            session.state, session.result = state, result
            await manager.apply(bot, event, 'Code', force=True)
            assert bridge.apply.await_count == 1, state
            called = bridge.apply.await_args
            assert called.args[0] is None and called.kwargs == {"force": True}, state

        # Without --force the same closed session stays closed.
        session.state, session.result = 'failed', None
        bridge.apply.reset_mock()
        await manager.apply(bot, event, 'Code')
        assert bridge.apply.await_count == 0
        assert reason(manager) == 'session_terminal'
    finally:
        await manager.close()
