from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from nonebot_plugin_onebot_luckperms.commands import admin
from nonebot_plugin_onebot_luckperms.bootstrap import ENV_SUPERUSERS_GROUP as GROUP
from nonebot_plugin_onebot_luckperms.backend import PermissionNode

class Matcher:
    async def send(self, message):
        pass

@pytest.mark.parametrize('action,args', [('clear', []), ('set', ['admin'])])
async def test_bulk_parent_edits_reject_protected_inheritance(action, args):
    client = AsyncMock()
    client.get_nodes.return_value = [PermissionNode('group.' + GROUP, type='inheritance'), PermissionNode('group.admin', type='inheritance')]
    with pytest.raises(admin.CommandUsageError):
        await admin._cmd_parent(Matcher(), client, 'useruuid', True, [action, *args])
    client.remove_nodes.assert_not_awaited()
    client.add_nodes.assert_not_awaited()

@pytest.mark.parametrize('action', ['add', 'remove', 'set'])
async def test_explicit_membership_edit_denied(action):
    client = AsyncMock()
    with pytest.raises(admin.CommandUsageError):
        await admin._cmd_parent(Matcher(), client, 'useruuid', True, [action, GROUP])
    client.get_nodes.assert_not_awaited()

@pytest.mark.parametrize('action', ['create', 'delete', 'setweight', 'setdisplayname'])
async def test_reserved_group_direct_mutation_denied(action):
    client = AsyncMock()
    with pytest.raises(admin.CommandUsageError):
        await admin._cmd_entity(Matcher(), client, 'group', GROUP, action, [])
    assert not client.mock_calls

@pytest.mark.parametrize('action', ['delete', 'promote', 'demote'])
async def test_user_destructive_operations_protect_membership(action):
    client = AsyncMock()
    client.get_nodes.return_value = [PermissionNode('group.' + GROUP, type='inheritance')]
    with pytest.raises(admin.CommandUsageError):
        await admin._cmd_entity(Matcher(), client, 'user', 'uuid', action, [])
    client.delete_user.assert_not_awaited()
    client.promote.assert_not_awaited()
    client.demote.assert_not_awaited()

async def test_low_level_mutation_guard_and_read_allowed():
    client = AsyncMock()
    protected = PermissionNode('GROUP.' + GROUP.upper(), type='inheritance')
    with pytest.raises(admin.CommandUsageError):
        await admin._remove_selected(Matcher(), client, 'user', 'uuid', [protected])
    with pytest.raises(admin.CommandUsageError):
        await admin._replace_selected(Matcher(), client, 'group', GROUP, [], PermissionNode('test'))
    client.get_group.return_value = {'name': GROUP}
    await admin._cmd_entity(Matcher(), client, 'group', GROUP, 'info', [])
    client.get_group.assert_awaited_once_with(GROUP)
    client.remove_nodes.assert_not_awaited()
    client.add_nodes.assert_not_awaited()
