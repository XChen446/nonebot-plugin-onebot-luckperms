"""Local production matcher -> adapter -> HTTP -> command/editor -> chat chain.

The loopback fixtures test propagation, not an official LP engine or public editor.
"""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from aiohttp import web
from nonebot import get_driver
from nonebot.adapters import Bot as BaseBot, Event
from nonebot.adapters.onebot.v11 import Adapter, Bot
from nonebot.matcher import Matcher
from nonebot.message import check_and_run_matcher
from nonebot.rule import Rule

import nonebot_plugin_onebot_luckperms as root
from nonebot_plugin_onebot_luckperms import message
from nonebot_plugin_onebot_luckperms.adapter import OneBotV11Resolver, set_resolver
from nonebot_plugin_onebot_luckperms.adapter.context import set_context, set_check_result
from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient
from nonebot_plugin_onebot_luckperms.backend.runtime import set_backend
from nonebot_plugin_onebot_luckperms.commands import admin
from nonebot_plugin_onebot_luckperms.core.context_provider import clear_providers
from nonebot_plugin_onebot_luckperms.editor import sessions
from tests.test_backend import endpoint, NODE
from tests.test_editor_bridge import scripted, SESSION
from tests.test_fault_commands import make_event


@pytest.fixture(autouse=True)
def isolated_integration():
    set_context(None)
    set_check_result(None)
    set_backend(None)
    set_resolver(OneBotV11Resolver())
    clear_providers()
    sessions.set_editor_manager(None)
    yield
    set_context(None)
    set_check_result(None)
    set_backend(None)
    set_resolver(None)
    clear_providers()
    sessions.set_editor_manager(None)


@asynccontextmanager
async def rest_plane(*, nodes_failure=None, add_failure=None):
    calls = []
    async def handler(request):
        calls.append((request.method, request.path, await request.json() if request.can_read_body else None))
        if request.path.endswith('/permission-check'):
            return web.json_response({'result': 'true'})
        if request.path.endswith('/nodes') and request.method == 'GET':
            if nodes_failure is not None:
                return web.Response(status=nodes_failure, text='Bearer TOPSECRET https://u:secret@invalid/rawpayload')
            return web.json_response([{**NODE, 'expiry': None}])
        if request.path.endswith('/nodes') and request.method == 'DELETE':
            return web.Response(text='ok')
        if request.path.endswith('/nodes') and request.method == 'PATCH':
            if add_failure is not None:
                return web.Response(status=add_failure, text='Bearer TOPSECRET rawpayload')
            return web.json_response([{**NODE, 'expiry': None}])
        return web.json_response({'healthy': True, 'details': {}})
    async with endpoint(handler) as url:
        client = LuckPermsClient(url, 'integration-not-real-key')
        set_backend(client)
        try:
            yield calls
        finally:
            set_backend(None)
            await client.close()


async def run_matcher(bot, event, text, results):
    async def handler(bot: BaseBot, event: Event, matcher: Matcher):
        checked = root.get_check_result()
        assert checked is not None and checked.allowed and checked.fault is None
        assert set(checked.decision_results) == {'integration.entry'}
        result = await admin._handler(bot, event, matcher, SimpleNamespace(extract_plain_text=lambda: text))
        results.append((event.group_id, result))
    matcher = Matcher.new(type_='message', rule=Rule(), permission=root.require('integration.entry'), handlers=[handler])
    try:
        await check_and_run_matcher(matcher, bot, event, {})
    finally:
        matcher.destroy()


@pytest.mark.parametrize('text,status,phase', [
    ('user 42 permission info', 503, 'read'),
    ('user 42 permission set example.use true', 401, 'preread'),
])
async def test_real_matcher_rest_read_failure_before_write(monkeypatch, text, status, phase):
    sent, records, results = [], [], []
    async def send(self, event, message, **kwargs):
        sent.append(str(message))
        return {'message_id': 1}
    monkeypatch.setattr(Bot, 'send', send)
    monkeypatch.setattr(message.logger, 'warning', lambda text, *args: records.append(text.format(*args)))
    bot, event = Bot(Adapter(get_driver()), self_id='900'), make_event(1)
    async with rest_plane(nodes_failure=status) as calls:
        await run_matcher(bot, event, text, results)
    result = results[0][1]
    assert result.outcome == 'not_started' and not result.write_attempted and result.delivery == 'sent'
    assert (result.fault.phase, result.fault.source, result.fault.status) == (phase, 'rest', status)
    assert result.fault.category == ('backend_auth' if status == 401 else 'http')
    assert not any(method in {'PATCH', 'DELETE', 'PUT'} for method, _, _ in calls)
    assert len([p for _, p, _ in calls if p.endswith('/nodes')]) == 1
    assert all('TOPSECRET' not in text and 'rawpayload' not in text and 'u:secret' not in text for text in sent + records)
    assert not any('写入结果未知' in text or '你没有执行' in text for text in sent)


@pytest.mark.parametrize('failure', [RuntimeError('TOPSECRET'), ValueError('TOPSECRET')])
async def test_real_matcher_successful_read_send_failure_is_only_delivery(monkeypatch, failure):
    results, records = [], []
    async def send(self, event, message, **kwargs):
        raise failure
    monkeypatch.setattr(Bot, 'send', send)
    monkeypatch.setattr(message.logger, 'warning', lambda text, *args: records.append(text.format(*args)))
    bot = Bot(Adapter(get_driver()), self_id='900')
    async with rest_plane() as calls:
        await run_matcher(bot, make_event(1), 'user 42 permission info', results)
    result = results[0][1]
    assert result.outcome == 'completed' and not result.write_attempted
    assert result.fault is None and result.delivery == 'failed' and result.secondary[-1].phase == 'send'
    assert len([p for _, p, _ in calls if p.endswith('/nodes')]) == 1
    assert all('TOPSECRET' not in record for record in records)


@pytest.mark.parametrize('status,expected', [(403, 'partial'), (503, 'unknown')])
async def test_real_matcher_replace_keeps_confirmed_remove_no_replay(monkeypatch, status, expected):
    results, sent = [], []
    async def send(self, event, message, **kwargs):
        sent.append(str(message))
        return {'message_id': 1}
    monkeypatch.setattr(Bot, 'send', send)
    bot = Bot(Adapter(get_driver()), self_id='900')
    # NODE is false/context-bound; this precise replacement selects it.
    async with rest_plane(add_failure=status) as calls:
        await run_matcher(bot, make_event(1), 'user 42 permission set example.use true group_id=123', results)
    result = results[0][1]
    assert result.outcome == expected and result.write_attempted
    assert 'remove' in result.completed_steps and 'add' not in result.completed_steps
    assert [m for m, p, _ in calls if p.endswith('/nodes')] == ['GET', 'DELETE', 'PATCH']
    assert result.fault.status == status and result.fault.phase == 'add'
    assert all('TOPSECRET' not in text and 'rawpayload' not in text for text in sent)


@pytest.mark.parametrize('status,outcome,send_failure', [
    (status, outcome, failure) for status, outcome in [('applied', 'completed'), ('partial', 'partial'), ('unknown', 'unknown')]
    for failure in [None, RuntimeError('TOPSECRET'), ValueError('TOPSECRET')]
] + [('rejected', 'rejected', ValueError('TOPSECRET'))])
async def test_real_matcher_bridge_consumer_terminal_and_delivery(monkeypatch, status, outcome, send_failure):
    results, sent, records = [], [], []
    async def send(self, event, message, **kwargs):
        sent.append(str(message))
        if send_failure is not None:
            raise send_failure
        return {'message_id': 1}
    monkeypatch.setattr(Bot, 'send', send)
    monkeypatch.setattr(message.logger, 'warning', lambda text, *args: records.append(text.format(*args)))
    bot, event = Bot(Adapter(get_driver()), self_id='900'), make_event(1)
    response = {'sessionId': SESSION['sessionId'], 'status': status, 'outcome': outcome, 'writeAttempted': True}
    if status == 'rejected':
        response = {'status': 'rejected', 'outcome': 'rejected', 'writeAttempted': False,
                    'error': {'code': 'permission_denied', 'phase': 'apply'}}
    elif status != 'applied':
        response['fault'] = {'code': 'backend_unavailable', 'phase': 'verify'}
    async with rest_plane():
        async with scripted(response, status=403 if status == 'rejected' else 200) as (bridge, calls):
            manager = sessions.EditorSessionManager(bridge)
            sessions.set_editor_manager(manager)
            async with scripted(SESSION) as (open_bridge, open_calls):
                manager.bridge = open_bridge
                await run_matcher(bot, event, 'editor', results)
                assert len(open_calls) == 1
            manager.bridge = bridge
            try:
                await run_matcher(bot, event, 'applyedits Code123', results)
                result = results[-1][1]
                assert result.outcome == outcome and result.write_attempted == (status != 'rejected')
                assert result.delivery == ('failed' if send_failure else 'sent')
                session = manager._sessions[SESSION['sessionId']]
                assert session.result.outcome == outcome and session.result.delivery == result.delivery
                assert session.result.fault is result.fault
                if status == 'rejected':
                    assert result.fault.code == 'permission_denied' and result.fault.phase == 'apply'
                    assert session.state == 'failed' and session.result.outcome == 'rejected'
                if send_failure:
                    assert result.secondary[-1].phase == 'send' and session.result.secondary[-1].phase == 'send'
                await run_matcher(bot, event, 'applyedits Code123', results)
                assert len(calls) == 1
                assert all('TOPSECRET' not in text and 'rawpayload' not in text for text in sent + records)
                assert not any('你没有执行' in text or '参数无效' in text for text in sent)
            finally:
                await manager.close()


async def test_concurrent_real_matchers_keep_diagnostics_and_send_separate(monkeypatch):
    results, sent = [], []
    async def send(self, event, message, **kwargs):
        sent.append(event.group_id)
        await asyncio.sleep(0)
        if event.group_id == 2:
            raise ValueError('TOPSECRET')
        return {'message_id': 1}
    monkeypatch.setattr(Bot, 'send', send)
    bot = Bot(Adapter(get_driver()), self_id='900')
    async with rest_plane():
        await asyncio.gather(run_matcher(bot, make_event(1), 'user 42 permission info', results),
                             run_matcher(bot, make_event(2), 'user 42 permission info', results))
    indexed = dict(results)
    assert indexed[1].delivery == 'sent' and indexed[2].delivery == 'failed'
    assert all(r.outcome == 'completed' and r.fault is None for r in indexed.values())
    assert root.get_check_result() is None and root.get_context() is None


@pytest.mark.parametrize('failure', [RuntimeError('TOPSECRET'), ValueError('TOPSECRET')])
async def test_public_report_and_unconfigured_editor_send_do_not_replace_primary(monkeypatch, failure):
    from nonebot_plugin_onebot_luckperms.commands.editor import handle_editor
    from unittest.mock import AsyncMock
    def broken(*args, **kwargs):
        raise failure
    monkeypatch.setattr(message.logger, 'warning', broken)
    root.report_fault(root.Fault('internal', 'message_load', 'message'))
    primary = asyncio.CancelledError('original cancel')
    matcher = SimpleNamespace(send=AsyncMock(side_effect=primary))
    with pytest.raises(asyncio.CancelledError) as caught:
        await handle_editor('bot', 'event', matcher, None, {'type': 'global'})
    assert caught.value is primary and matcher.send.await_count == 1


async def test_real_matcher_send_cancel_preserves_editor_terminal(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    original = asyncio.CancelledError('TOPSECRET original cancellation')
    captured, results = [], []
    async def send(self, event, message, **kwargs):
        if str(message).startswith('编辑已应用'):
            entered.set()
            await release.wait()
            raise original
        return {'message_id': 1}
    monkeypatch.setattr(Bot, 'send', send)
    bot, event = Bot(Adapter(get_driver()), self_id='900'), make_event(1)
    response = {'sessionId': SESSION['sessionId'], 'status': 'applied',
                'outcome': 'completed', 'writeAttempted': True}
    async with rest_plane():
        async with scripted(response) as (bridge, calls):
            manager = sessions.EditorSessionManager(bridge)
            sessions.set_editor_manager(manager)
            async with scripted(SESSION) as (open_bridge, _):
                manager.bridge = open_bridge
                await run_matcher(bot, event, 'editor', results)
            manager.bridge = bridge
            async def handler(bot: BaseBot, event: Event, matcher: Matcher):
                try:
                    await admin._handler(bot, event, matcher, SimpleNamespace(extract_plain_text=lambda: 'applyedits Code123'))
                except asyncio.CancelledError as error:
                    captured.append((error, manager.get_result()))
                    raise
            matcher = Matcher.new(type_='message', rule=Rule(), permission=root.require('integration.entry'), handlers=[handler])
            parent_check = root.get_check_result()
            task = asyncio.create_task(check_and_run_matcher(matcher, bot, event, {}))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert captured[0][0] is original
                result = captured[0][1]
                assert result.outcome == 'completed' and result.delivery == 'failed'
                assert manager._sessions[SESSION['sessionId']].result.outcome == 'completed'
                assert len(calls) == 1 and root.get_check_result() is parent_check
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                matcher.destroy()
                await manager.close()
