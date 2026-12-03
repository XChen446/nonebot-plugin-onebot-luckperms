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
    manager.apply.assert_awaited_once_with('bot','event','Code123')

async def test_missing_bridge_explains_configuration(monkeypatch):
    monkeypatch.setattr(sessions,'get_editor_manager',lambda:None)
    matcher=SimpleNamespace(send=AsyncMock())
    await admin._dispatch('bot','event',matcher,['editor'])
    assert 'OBLP_EDITOR_BRIDGE_URL' in matcher.send.await_args.args[0]
