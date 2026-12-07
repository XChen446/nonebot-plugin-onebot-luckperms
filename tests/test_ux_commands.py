from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from nonebot_plugin_onebot_luckperms.commands import admin
from nonebot_plugin_onebot_luckperms.backend import BackendHTTPError
from nonebot_plugin_onebot_luckperms.adapter.identity import Identity

async def test_public_help_no_backend_or_authorization(monkeypatch):
    gate=AsyncMock(return_value=False)
    monkeypatch.setattr(admin.permission_adapter,'check_permission',gate)
    matcher=SimpleNamespace(send=AsyncMock())
    await admin._dispatch(None,None,matcher,['help'])
    assert 'whoami' in matcher.send.await_args.args[0]
    gate.assert_not_awaited()

async def test_read_missing_entity_does_not_claim_unknown_write(monkeypatch):
    client = SimpleNamespace(get_group=AsyncMock(side_effect=BackendHTTPError(404)))
    monkeypatch.setattr(admin.permission_adapter, 'check_permission', AsyncMock(return_value=True))
    monkeypatch.setattr(admin, 'get_backend', lambda: client)
    matcher = SimpleNamespace(send=AsyncMock(), tracker=admin.OperationTracker())
    await admin._handler(None,None,matcher,SimpleNamespace(extract_plain_text=lambda:'group absent info'))
    # A failed entity read is a read fault, never an unknown write.
    assert matcher.tracker.write_attempted is False
    client.get_group.assert_awaited_once()

async def test_identity_only_reports_current_subject(monkeypatch):
    from nonebot_plugin_onebot_luckperms.adapter import identity
    resolver=SimpleNamespace(resolve=AsyncMock(return_value=Identity('42','onebot_v11',role='member')))
    monkeypatch.setattr(identity,'get_resolver',lambda:resolver)
    matcher=SimpleNamespace(send=AsyncMock())
    await admin._dispatch('bot','event',matcher,['whoami'])
    assert '42' in matcher.send.await_args.args[0] and 'uuid:' in matcher.send.await_args.args[0]
