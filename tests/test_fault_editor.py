"""Production consumer entry regressions; local fixtures are not official E2E."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_onebot_luckperms import message
from nonebot_plugin_onebot_luckperms.editor import sessions
from nonebot_plugin_onebot_luckperms.editor.bridge import _http_error
from nonebot_plugin_onebot_luckperms.faults import Fault, OperationResult, CheckResult
from nonebot_plugin_onebot_luckperms.commands.editor import handle_editor, handle_apply, handle_trust
from tests.test_editor_sessions import harness, opened, realtime_open


@pytest.mark.parametrize('operation', ['open', 'trust', 'apply'])
@pytest.mark.parametrize('fault', [None, Fault('not_initialized', 'permission_check', 'adapter'),
                                  Fault('identity', 'identity', 'adapter'), Fault('context', 'context', 'adapter'),
                                  Fault('backend_auth', 'permission_check', 'rest', status=401)])
async def test_authorization_check_snapshot_consumed_once(harness, monkeypatch, operation, fault):
    manager, bridge, gate, _, bot, event = harness
    gate.return_value = False
    calls = []
    def broken(*args, **kwargs):
        calls.append(args)
        raise RuntimeError('sink')
    monkeypatch.setattr(message.logger, 'warning', broken)
    monkeypatch.setattr(sessions.permission_adapter, 'get_check_result', lambda: CheckResult(False, {}, fault), raising=False)
    result = await getattr(manager, operation + '_result')(bot, event, {'type': 'global'} if operation == 'open' else 'abcd-0123' if operation == 'trust' else 'Code')
    assert result.outcome == ('not_started' if fault else 'rejected')
    assert result.fault is fault and not result.write_attempted
    assert len(calls) == int(fault is not None)
    assert gate.await_count == 1 and bridge.create_session.await_count == bridge.apply.await_count == 0


@pytest.mark.parametrize('status,code,phase,outcome,attempted', [
    (401, 'unauthorized', 'initialize', 'rejected', False),
    (403, 'permission_denied', 'apply', 'rejected', False),
    (403, 'argument_permission_denied', 'apply', 'rejected', False),
    (403, 'scope_expansion', 'apply', 'rejected', False),
    (409, 'snapshot_conflict', 'apply', 'rejected', False),
    (409, 'snapshot_conflict', 'verify', 'unknown', True),
    (503, 'backend_unavailable', 'verify', 'unknown', True),
])
async def test_safe_http_results_consumed_without_status_guess(harness, status, code, phase, outcome, attempted):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.apply.side_effect = _http_error(status, {'status': 'rejected', 'error': {'code': code, 'phase': phase, 'message': 'SECRET nonce bearer'},
                                                 'outcome': outcome, 'writeAttempted': attempted}, 'apply')
    result = await manager.apply_result(bot, event, 'Code')
    assert (result.outcome, result.write_attempted, result.fault.code, result.fault.phase) == (outcome, attempted, code, phase)
    await manager.apply(bot, event, 'Code')
    assert bridge.apply.await_count == 1


@pytest.mark.parametrize('operation', ['open', 'trust'])
@pytest.mark.parametrize('failure', [RuntimeError('SECRET'), ValueError('SECRET')])
async def test_open_trust_delivery_no_repeat(harness, operation, failure):
    manager, bridge, bot, event = await realtime_open(harness)
    try:
        matcher = SimpleNamespace(send=AsyncMock(side_effect=failure))
        if operation == 'open':
            bridge.create_session.return_value = {**bridge.create_session.return_value, 'sessionId': 'Next', 'url': 'https://luckperms.net/editor/Next'}
            with pytest.raises(type(failure)):
                await handle_editor(bot, event, matcher, manager, {'type': 'global'})
            assert bridge.create_session.await_count == 2
        else:
            with pytest.raises(type(failure)):
                await handle_trust(bot, event, matcher, manager, 'abcd-0123')
            assert bridge.trust.await_count == 1
        assert manager.get_result().outcome == 'completed' and manager.get_result().delivery == 'failed'
    finally:
        await manager.close()


@pytest.mark.parametrize('reply', [
    {'status': 'rejected'},
    {'status': 'unknown', 'outcome': 'unknown', 'writeAttempted': True, 'fault': {'code': 'trust_readback_failed', 'phase': 'verify'}},
    {'status': 'partial', 'outcome': 'partial', 'writeAttempted': True, 'fault': {'code': 'snapshot_conflict', 'phase': 'verify'}},
])
async def test_trust_uncertainty_blocks_apply_and_retrust(harness, reply):
    manager, bridge, bot, event = await realtime_open(harness)
    bridge.trust.return_value = {'sessionId': 'abc123', **reply}
    try:
        text = await manager.trust(bot, event, 'abcd-0123')
        assert text and 'abcd-0123' not in text
        result = manager.get_result()
        assert result.outcome in {'unknown', 'partial'} and result.write_attempted
        await manager.trust(bot, event, 'abcd-0123')
        await manager.apply(bot, event, 'Code')
        assert bridge.trust.await_count == 1 and bridge.apply.await_count == 0
    finally:
        await manager.close()


@pytest.mark.parametrize('kind,suffix', [
    (kind, suffix) for kind in ['partial', 'unknown', 'applied']
    for suffix in [[{'type': 'closed'}], [{'type': 'rejected'}, {'type': 'closed'}],
                   [{'type': 'followup_failed', 'secondary': [{'code': 'bytebin_unavailable', 'phase': 'followup'}]}, {'type': 'closed'}]]
    if not (suffix == [{'type': 'closed'}] and kind in {'partial', 'unknown'})
    and not (kind == 'applied' and suffix[0]['type'] == 'followup_failed')
])
async def test_composite_events_keep_first_terminal(harness, kind, suffix):
    primary = {'type': kind}
    if kind != 'applied':
        primary['fault'] = {'code': 'snapshot_conflict', 'phase': 'verify'}
    manager, bridge, bot, event = await realtime_open(harness, [primary, *suffix])
    try:
        await asyncio.wait_for(next(iter(manager._listeners.values())), 1)
        session = manager._sessions['abc123']
        assert session.result.outcome == ('completed' if kind == 'applied' else kind)
        assert not manager._listeners
        if kind != 'applied':
            assert session.result.fault.code == 'snapshot_conflict' and session.blocked_result is session.result
        await manager.apply(bot, event, 'Code')
        assert bridge.apply.await_count == 0
        assert all('SECRET' not in c.args[1] for c in bot.send.await_args_list)
    finally:
        await manager.close()


@pytest.mark.parametrize('suffix', [[{'type': 'closed'}], [{'type': 'unknown'}], [{'type': 'followup_failed'}, {'type': 'closed'}],
                                   [{'type': 'closed', 'fault': {'code': 'SECRET', 'phase': 'close'}}]])
async def test_manual_result_survives_later_event_or_invalid_batch(harness, suffix):
    manager, bridge, bot, event = await realtime_open(harness)
    bridge.events.return_value['events'] = suffix
    try:
        result = await manager.apply_result(bot, event, 'Code')
        task = next(iter(manager._listeners.values()))
        await asyncio.wait_for(task, 1)
        assert manager._sessions['abc123'].result.outcome == 'completed'
        assert result.outcome == 'completed' and bridge.apply.await_count == 1
    finally:
        await manager.close()


async def test_cancel_before_session_lock_releases_local_reservation(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    session = manager._sessions['abc123']
    await session.lock.acquire()
    task = asyncio.create_task(manager.apply_result(bot, event, 'Code'))
    await asyncio.sleep(0)
    assert session.state == 'applying'
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    session.lock.release()
    assert session.state == 'ready' and bridge.apply.await_count == 0
    assert (await manager.apply_result(bot, event, 'Code')).outcome == 'completed'


async def test_result_snapshot_not_inherited_by_child_task(harness):
    manager, _, _, _, bot, event = harness
    await manager.open_result(bot, event, {'type': 'global'})
    async def child():
        return manager.get_result()
    assert await asyncio.create_task(child()) is None


async def test_buffered_command_delivery_stays_pending(harness, monkeypatch):
    manager, bridge, _, _, bot, event = harness
    deferred = []
    matcher = SimpleNamespace(send=AsyncMock(), defer_delivery=lambda m, r: deferred.append((m, r)))
    await handle_editor(bot, event, matcher, manager, {'type': 'global'})
    assert deferred[0][0] is manager and deferred[0][1].delivery == 'pending'
    assert manager.get_result().delivery == 'pending' and bridge.create_session.await_count == 1
    calls = []
    def broken(*args, **kwargs):
        calls.append(args)
        raise RuntimeError('sink')
    monkeypatch.setattr(message.logger, 'warning', broken)
    applied = await manager.apply_result(bot, event, 'Code')
    delivered = manager.record_delivery(applied, False)
    assert delivered is manager.get_result() and delivered is manager._sessions['abc123'].result
    assert delivered.outcome == 'completed' and delivered.delivery == 'failed'
    assert delivered.fault is None and delivered.secondary == (Fault('transport', 'send', 'message'),)
    assert len(calls) == 1 and bridge.apply.await_count == 1


@pytest.mark.parametrize('outcome,phase,attempted', [('rejected', 'trust', False), ('unknown', 'verify', True)])
async def test_actual_client_trust_conflict_to_consumer(harness, outcome, phase, attempted):
    from tests.test_editor_bridge import scripted
    manager, bridge, bot, event = await realtime_open(harness)
    response = {'status': 'rejected', 'outcome': outcome, 'writeAttempted': attempted,
                'error': {'code': 'snapshot_conflict', 'phase': phase, 'message': 'SECRET nonce'}}
    try:
        async with scripted(response, status=409) as (client, calls):
            bridge.trust.side_effect = client.trust
            result = await manager.trust_result(bot, event, 'abcd-0123')
            assert (result.outcome, result.write_attempted, result.fault.code, result.fault.phase) == (outcome, attempted, 'snapshot_conflict', phase)
            assert len(calls) == 1 and bridge.trust.await_count == 1
    finally:
        await manager.close()


@pytest.mark.parametrize('events', [
    [{'type': 'unknown', 'fault': {'code': 'holder_missing', 'phase': 'verify'}}, {'type': 'closed'}],
    [{'type': 'partial', 'fault': {'code': 'snapshot_conflict', 'phase': 'verify'}}, {'type': 'closed'}],
    [{'type': 'applied'}, {'type': 'followup_failed', 'secondary': [{'code': 'bytebin_unavailable', 'phase': 'followup'}]}, {'type': 'closed'}],
])
async def test_actual_client_events_to_listener(harness, events):
    from tests.test_editor_bridge import scripted
    manager, bridge, bot, event = await realtime_open(harness)
    events[-1]['secondary'] = [{'code': 'internal_failure', 'phase': 'close'}]
    response = {'sessionId': 'abc123', 'currentSessionId': 'abc123', 'expiresAt': int(time.time()) + 300, 'events': events}
    try:
        async with scripted(response) as (client, calls):
            bridge.events.side_effect = client.events
            await asyncio.wait_for(next(iter(manager._listeners.values())), 1)
            session = manager._sessions['abc123']
            result = session.result
            assert result.outcome == ('completed' if events[0]['type'] == 'applied' else events[0]['type'])
            assert not manager._listeners
            assert Fault('internal', 'close', 'bridge', code='internal_failure') in result.secondary
            if events[0]['type'] != 'applied':
                assert result.fault.code == events[0]['fault']['code']
                assert result.fault.phase == 'verify' and result.fault.source == 'bridge'
                assert session.blocked_result is session.result
            else:
                assert result.fault is None
                assert result.secondary[0] == Fault('unavailable', 'followup', 'bridge', code='bytebin_unavailable')
            await manager.apply(bot, event, 'Code')
            assert len(calls) == 1 and bridge.apply.await_count == 0
            assert all('SECRET' not in c.args[1] for c in bot.send.await_args_list)
    finally:
        await manager.close()


async def test_completed_followup_then_close_does_not_discard_application(harness):
    manager, bridge, bot, event = await realtime_open(harness)
    expiry = int(time.time()) + 400
    bridge.events.return_value = {'sessionId': 'abc123', 'currentSessionId': 'Next', 'expiresAt': expiry,
                                 'events': [{'type': 'applied', 'newSessionId': 'Next', 'expiresAt': expiry},
                                            {'type': 'followup_failed', 'secondary': [{'code': 'internal_failure', 'phase': 'followup'}]},
                                            {'type': 'closed'}]}
    try:
        await asyncio.wait_for(next(iter(manager._listeners.values())), 1)
        session = manager._sessions['abc123']
        assert session.result.outcome == 'completed' and not manager._listeners
        assert session.result.secondary[0].phase == 'followup' and 'Next' not in manager._sessions
        await manager.apply(bot, event, 'Code')
        assert bridge.apply.await_count == 0
    finally:
        await manager.close()


@pytest.mark.parametrize('operation,outcome', [
    (operation, outcome) for operation in ['open', 'trust', 'apply']
    for outcome in ['rejected', 'completed', 'partial', 'unknown']
    if (operation, outcome) != ('open', 'partial')
])
async def test_editor_result_survives_real_logger_failure(harness, monkeypatch, operation, outcome):
    from nonebot_plugin_onebot_luckperms import message
    manager, bridge, _, _, bot, event = harness
    if operation == 'trust':
        bridge.trust = AsyncMock()
        bridge.create_session.return_value['realtime'] = True
        bridge.events = AsyncMock()
        monkeypatch.setattr(manager, '_start_listener', lambda *args: None)
    if operation != 'open':
        await opened(harness)
    secondary = Fault('internal', 'cleanup', 'bridge', code='internal_failure')
    response = {'outcome': outcome, 'writeAttempted': outcome != 'rejected', 'sessionId': 'abc123'}
    if outcome in {'partial', 'unknown'}:
        response['fault'] = {'code': 'backend_unavailable', 'phase': 'verify'}
    if outcome == 'completed':
        response['secondary'] = [{'code': 'internal_failure', 'phase': 'cleanup'}]
    method = bridge.create_session if operation == 'open' else bridge.trust if operation == 'trust' else bridge.apply
    if operation == 'open':
        if outcome == 'completed':
            method.return_value.update(response)
        else:
            error = _http_error(503 if outcome == 'unknown' else 403,
                                {'status': 'rejected', 'outcome': outcome, 'writeAttempted': outcome != 'rejected',
                                 'error': {'code': 'backend_unavailable' if outcome == 'unknown' else 'permission_denied', 'phase': 'open'}}, 'open')
            method.side_effect = error
    else:
        response['status'] = ('trusted' if operation == 'trust' else 'applied') if outcome == 'completed' else outcome
        if outcome == 'rejected' and operation == 'apply':
            method.side_effect = _http_error(403, {'status': 'rejected', 'outcome': 'rejected', 'writeAttempted': False,
                                                 'error': {'code': 'permission_denied', 'phase': 'apply'}}, 'apply')
        else:
            if outcome == 'rejected':
                response['secondary'] = [{'code': 'internal_failure', 'phase': 'cleanup'}]
            method.return_value = response
    warning = SimpleNamespace(calls=0)
    def broken_warning(*args, **kwargs):
        warning.calls += 1
        raise RuntimeError('SECRET logger payload')
    monkeypatch.setattr(message.logger, 'warning', broken_warning)
    arg = {'type': 'global'} if operation == 'open' else 'abcd-0123' if operation == 'trust' else 'Code'
    try:
        result = await getattr(manager, operation + '_result')(bot, event, arg)
        assert result.outcome == outcome and result.write_attempted == (outcome != 'rejected')
        assert result is manager.get_result()
        assert warning.calls >= 1
        assert method.await_count == 1
        if outcome == 'completed':
            assert result.fault is None and result.secondary == (secondary,)
        if operation in {'trust', 'apply'} and outcome in {'partial', 'unknown'}:
            await getattr(manager, operation + '_result')(bot, event, arg)
            assert method.await_count == 1
        if outcome in {'partial', 'unknown'}:
            assert result.fault.category == 'unavailable'
    finally:
        await manager.close()


@pytest.mark.parametrize('status', ['applied', 'no_changes', 'partial', 'unknown'])
@pytest.mark.parametrize('failure', [RuntimeError('SECRET'), ValueError('SECRET'), asyncio.CancelledError('original send cancellation')])
async def test_send_cancel_survives_real_logger_failure(harness, monkeypatch, status, failure):
    from nonebot_plugin_onebot_luckperms import message
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.apply.return_value['status'] = status
    warning = SimpleNamespace(call_count=0)
    def broken_warning(*args, **kwargs):
        warning.call_count += 1
        raise RuntimeError('SECRET log fault')
    monkeypatch.setattr(message.logger, 'warning', broken_warning)
    matcher = SimpleNamespace(send=AsyncMock(side_effect=failure))
    with pytest.raises(type(failure)) as caught:
        await handle_apply(bot, event, matcher, manager, 'Code')
    assert caught.value is failure
    result = manager.get_result()
    assert result.outcome == ('completed' if status in {'applied', 'no_changes'} else status)
    assert result.delivery == 'failed' and result.secondary[-1] == Fault('transport', 'send', 'message')
    assert manager._sessions['abc123'].result is result and bridge.apply.await_count == 1
    assert warning.call_count >= 1


@pytest.mark.parametrize('mode', ['primary', 'secondary', 'listener_failure', 'creation_failure', 'cancel'])
async def test_listener_reports_cannot_escape_or_erase_result(harness, monkeypatch, mode):
    from nonebot_plugin_onebot_luckperms import message
    event_fault = {'code': 'snapshot_conflict', 'phase': 'verify'}
    events = [{'type': 'partial', 'fault': event_fault}, {'type': 'closed'}]
    if mode == 'secondary':
        events = [{'type': 'applied'}, {'type': 'followup_failed', 'secondary': [{'code': 'bytebin_unavailable', 'phase': 'followup'}]}, {'type': 'closed'}]
    manager, bridge, bot, event = await realtime_open(harness, events)
    calls = []
    def broken_warning(*args, **kwargs):
        calls.append(args)
        raise RuntimeError('SECRET log fault')
    monkeypatch.setattr(message.logger, 'warning', broken_warning)
    task = next(iter(manager._listeners.values()))
    creation = manager.get_result()
    if mode in {'listener_failure', 'creation_failure', 'cancel'}:
        if mode != 'creation_failure':
            result = await manager.apply_result(bot, event, 'Code')
        if mode in {'listener_failure', 'creation_failure'}:
            bridge.events.side_effect = ValueError('SECRET original listener error')
        else:
            await asyncio.sleep(0)
            task.cancel()
    try:
        if mode == 'cancel':
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await asyncio.wait_for(task, 1)
        await asyncio.sleep(0)
        session = manager._sessions['abc123']
        if mode != 'creation_failure':
            assert session.result.outcome == ('partial' if mode == 'primary' else 'completed')
        if mode == 'primary':
            assert session.result.fault == Fault('http', 'verify', 'bridge', code='snapshot_conflict')
        if mode == 'secondary':
            assert session.result.secondary[0] == Fault('unavailable', 'followup', 'bridge', code='bytebin_unavailable')
        assert calls and not manager._listeners
        if mode == 'creation_failure':
            assert manager.get_result() is creation and creation.outcome == 'completed'
            assert any('events' in args for args in calls)
        assert bridge.apply.await_count == (1 if mode in {'listener_failure', 'cancel'} else 0)
        assert all('SECRET' not in c.args[1] for c in bot.send.await_args_list)
    finally:
        await manager.close()


async def test_close_original_error_survives_report_failure(harness, monkeypatch):
    from nonebot_plugin_onebot_luckperms import message
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    result = await manager.apply_result(bot, event, 'Code')
    original = OSError('original bridge close failure')
    bridge.close.side_effect = original
    def broken_warning(*args, **kwargs):
        raise RuntimeError('SECRET log fault')
    monkeypatch.setattr(message.logger, 'warning', broken_warning)
    with pytest.raises(OSError) as caught:
        await manager.close()
    assert caught.value is original
    assert manager.get_result() is result and result.outcome == 'completed'
    assert bridge.apply.await_count == bridge.close.await_count == 1


async def test_diagnostic_cancel_is_not_swallowed(harness, monkeypatch):
    from nonebot_plugin_onebot_luckperms import message
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    bridge.apply.return_value['status'] = 'partial'
    cancel = asyncio.CancelledError('diagnostic cancellation')
    def cancelled_warning(*args, **kwargs):
        raise cancel
    monkeypatch.setattr(message.logger, 'warning', cancelled_warning)
    with pytest.raises(asyncio.CancelledError) as caught:
        await manager.apply_result(bot, event, 'Code')
    assert caught.value is cancel
    assert manager.get_result().outcome == 'partial'
    assert manager._sessions['abc123'].result.outcome == 'partial' and bridge.apply.await_count == 1



@pytest.mark.parametrize('result_outcome,trust_outcome', [('completed', 'unknown'), ('rejected', 'partial'), ('unknown', 'completed'), ('partial', 'rejected')])
async def test_replay_checks_both_results_without_masking(harness, result_outcome, trust_outcome):
    manager, bridge, bot, event = await realtime_open(harness)
    session = manager._sessions['abc123']
    session.result = OperationResult(result_outcome, result_outcome != 'rejected')
    session.trust_result = OperationResult(trust_outcome, trust_outcome != 'rejected')
    try:
        result = await manager.apply_result(bot, event, 'Code')
        assert result.outcome in {'partial', 'unknown'}
        await manager.trust_result(bot, event, 'abcd-0123')
        await asyncio.wait_for(next(iter(manager._listeners.values())), 1)
        bridge.apply.assert_not_awaited()
        bridge.trust.assert_not_awaited()
        bridge.events.assert_not_awaited()
    finally:
        await manager.close()


async def test_state_unknown_without_result_still_blocks_apply(harness):
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    manager._sessions['abc123'].state = 'unknown'
    result = await manager.apply_result(bot, event, 'Code')
    assert result.outcome == 'unknown' and result.write_attempted
    bridge.apply.assert_not_awaited()


async def test_local_cooldown_reaches_consumer_as_fixed_notice(harness):
    """A parked write keeps the real outcome and never replays or sleeps."""
    from tests.test_editor_bridge import scripted
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    payload = {'status': 'rejected', 'outcome': 'rejected', 'writeAttempted': False,
               'error': {'code': 'rate_limited', 'phase': 'apply', 'retryAfterSeconds': 30}}
    try:
        async with scripted(payload, status=429) as (client, calls):
            bridge.apply.side_effect = client.apply
            text = await manager.apply(bot, event, 'Code')
            assert 'SECRET' not in text and 'test-secret' not in text
            result = manager.get_result()
            assert (result.outcome, result.write_attempted) == ('rejected', False)
            assert result.fault.code == 'rate_limited' and len(calls) == 1
            # The cooldown the server asked for is surfaced, without resending.
            assert result.fault.retry_after == 30
            # A second attempt sends nothing and reuses the same safe wording.
            again = await manager.apply(bot, event, 'Code')
            assert again and len(calls) == 1
            assert manager._sessions['abc123'].result.outcome == 'rejected'
    finally:
        await manager.close()


async def test_authoritative_unknown_rate_limit_is_not_downgraded(harness):
    """A 429 after a real POST keeps unknown and forbids the repeat."""
    from tests.test_editor_bridge import scripted
    manager, bridge, _, _, bot, event = harness
    await opened(harness)
    payload = {'status': 'rejected', 'error': {'code': 'rate_limited', 'phase': 'apply'}}
    try:
        async with scripted(payload, status=429) as (client, calls):
            bridge.apply.side_effect = client.apply
            text = await manager.apply(bot, event, 'Code')
            result = manager.get_result()
            assert result.outcome == 'unknown' and result.write_attempted
            assert result.fault.code == 'rate_limited'
            assert text
            assert manager._sessions['abc123'].blocked_result is result
            await manager.apply(bot, event, 'Code')
            assert len(calls) == 1 and bridge.apply.await_count == 1
    finally:
        await manager.close()


async def test_trust_and_open_cooldowns_stay_non_destructive(harness):
    from tests.test_editor_bridge import scripted
    manager, bridge, bot, event = await realtime_open(harness)
    payload = {'status': 'rejected', 'outcome': 'rejected', 'writeAttempted': False,
               'error': {'code': 'rate_limited', 'phase': 'trust', 'retryAfterSeconds': 12}}
    payload['error']['phase'] = 'trust'
    try:
        async with scripted(payload, status=429) as (client, calls):
            bridge.trust.side_effect = client.trust
            text = await manager.trust(bot, event, 'abcd-0123')
            assert text and 'abcd-0123' not in text
            assert manager.get_result().fault.retry_after == 12
            assert manager._sessions['abc123'].trust_result.outcome == 'rejected'
            assert len(calls) == 1
    finally:
        await manager.close()


async def test_open_cooldown_keeps_existing_session_untouched(harness):
    from tests.test_editor_bridge import scripted
    manager, bridge, _, _, bot, event = harness
    payload = {'status': 'rejected', 'outcome': 'rejected', 'writeAttempted': False,
               'error': {'code': 'rate_limited', 'phase': 'open', 'retryAfterSeconds': 5}}
    async with scripted(payload, status=429) as (client, calls):
        bridge.create_session.side_effect = client.create_session
        text = await manager.open(bot, event, {'type': 'global'})
        assert text and 'luckperms.net' not in text
        assert manager.get_result().fault.retry_after == 5
        assert manager.get_result().outcome == 'rejected' and len(calls) == 1
        assert not manager._sessions


async def test_close_event_does_not_overwrite_rate_limited_result(harness):
    manager, bridge, bot, event = await realtime_open(
        harness, [{'type': 'closed'}, {'type': 'closed'}])
    try:
        await asyncio.wait_for(next(iter(manager._listeners.values())), 1)
        session = manager._sessions['abc123']
        assert session.result is None or session.result.outcome != 'completed'
        assert all('SECRET' not in c.args[1] for c in bot.send.await_args_list)
    finally:
        await manager.close()
