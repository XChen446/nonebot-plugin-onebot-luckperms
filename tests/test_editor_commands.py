from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from nonebot_plugin_onebot_luckperms.commands import admin
from nonebot_plugin_onebot_luckperms.editor import sessions

@pytest.mark.parametrize('parts,scope', [(['editor'], {'type':'global'}), (['user','42','editor'], {'type':'user','id':admin._subject('42')}), (['group','staff','editor'], {'type':'group','id':'staff'})])
async def test_editor_routes_to_manager(monkeypatch, parts, scope):
    manager=SimpleNamespace(open=AsyncMock(return_value='official editor link'), apply=AsyncMock())
    monkeypatch.setattr(sessions,'get_editor_manager',lambda:manager)
    matcher=SimpleNamespace(send=AsyncMock())
    await admin._dispatch('bot','event',matcher,parts)
    manager.open.assert_awaited_once_with('bot','event',scope)
    matcher.send.assert_awaited_once_with('official editor link')

@pytest.mark.parametrize('command',['apply','applyedits'])
async def test_apply_routes_code(monkeypatch,command):
    manager=SimpleNamespace(open=AsyncMock(),apply=AsyncMock(return_value='应用完成'))
    monkeypatch.setattr(sessions,'get_editor_manager',lambda:manager)
    matcher=SimpleNamespace(send=AsyncMock())
    await admin._dispatch('bot','event',matcher,[command,'Code123'])
    manager.apply.assert_awaited_once_with('bot','event','Code123', force=False)


@pytest.mark.parametrize('command',['apply','applyedits'])
async def test_force_flag_is_forwarded(monkeypatch,command):
    manager=SimpleNamespace(open=AsyncMock(),apply=AsyncMock(return_value='应用完成'))
    monkeypatch.setattr(sessions,'get_editor_manager',lambda:manager)
    matcher=SimpleNamespace(send=AsyncMock())
    await admin._dispatch('bot','event',matcher,[command,'Code123','--force'])
    manager.apply.assert_awaited_once_with('bot','event','Code123', force=True)

async def test_missing_bridge_explains_configuration(monkeypatch):
    monkeypatch.setattr(sessions,'get_editor_manager',lambda:None)
    matcher=SimpleNamespace(send=AsyncMock())
    await admin._dispatch('bot','event',matcher,['editor'])
    assert 'OBLP_EDITOR_BRIDGE_URL' in matcher.send.await_args.args[0]


async def test_handle_trust_typed_delegate_and_unconfigured():
    from nonebot_plugin_onebot_luckperms.commands.editor import handle_trust
    manager = SimpleNamespace(trust=AsyncMock(return_value='官方已确认'))
    matcher = SimpleNamespace(send=AsyncMock())
    await handle_trust('bot', 'event', matcher, manager, 'abcd-0123')
    manager.trust.assert_awaited_once_with('bot', 'event', 'abcd-0123')
    matcher.send.assert_awaited_once_with('官方已确认')
    await handle_trust('bot', 'event', matcher, None, 'abcd-0123')
    # Unconfigured must still produce a message and must not call the manager.
    assert matcher.send.await_count == 2
    manager.trust.assert_awaited_once()


async def test_trust_send_failure_not_reinvoked():
    from nonebot_plugin_onebot_luckperms.commands.editor import handle_trust
    manager = SimpleNamespace(trust=AsyncMock(return_value='官方已确认'))
    matcher = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError('chat failed')))
    with pytest.raises(RuntimeError):
        await handle_trust('bot', 'event', matcher, manager, 'abcd-0123')
    assert manager.trust.await_count == 1


async def test_admin_trust_route_passes_only_nonce(monkeypatch):
    manager = SimpleNamespace(trust=AsyncMock(return_value='官方已确认'))
    monkeypatch.setattr(sessions, 'get_editor_manager', lambda: manager)
    matcher = SimpleNamespace(send=AsyncMock())
    await admin._dispatch('bot', 'event', matcher, ['trusteditor', 'abcd-0123'])
    manager.trust.assert_awaited_once_with('bot', 'event', 'abcd-0123')
    matcher.send.assert_awaited_once_with('官方已确认')


@pytest.mark.parametrize('nonce', ['https://evil/key', 'permission.set', '/lp apply', 'A' * 129, '汉字', 'a\n', 'Nonce123', 'ABCD-0123', 'abcd-012g', 'abcd0123', 'abcd-0123\n'])
async def test_admin_trust_route_rejects_arbitrary_text(monkeypatch, nonce):
    manager = SimpleNamespace(trust=AsyncMock())
    monkeypatch.setattr(sessions, 'get_editor_manager', lambda: manager)
    matcher = SimpleNamespace(send=AsyncMock())
    await admin._dispatch('bot', 'event', matcher, ['trusteditor', nonce])
    manager.trust.assert_not_awaited()
    # The rejection must tell the user the expected nonce format.
    assert 'xxxx-xxxx' in matcher.send.await_args.args[0]


async def test_admin_trust_route_rejects_extra_arguments(monkeypatch):
    manager = SimpleNamespace(trust=AsyncMock())
    monkeypatch.setattr(sessions, 'get_editor_manager', lambda: manager)
    matcher = SimpleNamespace(send=AsyncMock())
    with pytest.raises(admin.CommandUsageError):
        await admin._dispatch('bot', 'event', matcher, ['trusteditor', 'Nonce', 'command'])
    manager.trust.assert_not_awaited()
