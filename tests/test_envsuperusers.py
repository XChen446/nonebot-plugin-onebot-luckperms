"""Reserved group lifecycle tests, not a local permission evaluator."""
from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_onebot_luckperms.bootstrap import (
    ENV_SUPERUSERS_GROUP, configured_subjects, rebuild_envsuperusers,
)
from nonebot_plugin_onebot_luckperms.adapter.identity import subject_for_user
from nonebot_plugin_onebot_luckperms.backend import BackendHTTPError, ContextSet, PermissionNode


def test_multiple_accounts_and_onebot_prefix():
    assert set(configured_subjects({'42', 'onebot:43', 'onebot:42', 'other:42'})) == {
        subject_for_user('42'), subject_for_user('43')}


@pytest.mark.parametrize('value', ['', 'onebot:', 'uuid:abc', 'onebot:abc', ' 42', 42])
def test_invalid_onebot_entries(value):
    if value == 'uuid:abc':
        assert configured_subjects([value]) == ()  # Other adapter, not a QQ identity.
    else:
        with pytest.raises(ValueError):
            configured_subjects([value])


def backend():
    client = AsyncMock()
    client.list_groups.return_value = []
    groupnode = PermissionNode('luckperms.*', type='permission')
    parent = PermissionNode('group.' + ENV_SUPERUSERS_GROUP, type='inheritance')
    async def nodes(kind, subject):
        return [groupnode] if kind == 'group' else [parent]
    client.get_nodes.side_effect = nodes
    client.search_users.side_effect = [[], [], [{'uniqueId': subject_for_user('42'), 'results': []}]]
    return client


async def test_rebuild_removes_old_reference_before_delete_then_grants_current():
    client = backend()
    old = PermissionNode('group.' + ENV_SUPERUSERS_GROUP, type='inheritance')
    manual = PermissionNode('luckperms.*', type='permission')
    client.search_users.side_effect = [
        [{'uniqueId': subject_for_user('41'), 'results': []}], [],
        [{'uniqueId': subject_for_user('42'), 'results': []}]]
    async def nodes(kind, subject):
        if kind == 'group':
            return [manual]
        return [old, manual]
    client.get_nodes.side_effect = nodes
    await rebuild_envsuperusers(client, {'42'})
    client.remove_nodes.assert_awaited_once_with('user', subject_for_user('41'), [old])
    client.delete_group.assert_awaited_once_with(ENV_SUPERUSERS_GROUP)
    client.create_group.assert_awaited_once_with(ENV_SUPERUSERS_GROUP)
    assert client.add_nodes.await_args_list[-1].args == (
        'user', subject_for_user('42'), [PermissionNode('group.' + ENV_SUPERUSERS_GROUP)])
    calls = [c[0] for c in client.mock_calls]
    assert calls.index('remove_nodes') < calls.index('delete_group') < calls.index('create_group')


async def test_empty_list_still_rebuilds_but_does_not_grant_users():
    client = backend()
    client.search_users.side_effect = [[], [], []]
    await rebuild_envsuperusers(client, set())
    assert client.add_nodes.await_count == 1
    assert client.add_nodes.await_args.args[0] == 'group'


async def test_absent_group_is_rebuilt():
    client = backend()
    client.delete_group.side_effect = BackendHTTPError(404)
    await rebuild_envsuperusers(client, {'42'})
    client.create_group.assert_awaited_once()


async def test_invalid_configuration_is_rejected_before_any_backend_mutation():
    client = backend()
    with pytest.raises(ValueError):
        await rebuild_envsuperusers(client, {'onebot:not-a-qq'})
    assert not client.mock_calls


async def test_failed_reference_removal_aborts_before_group_recreation():
    client = backend()
    client.search_users.side_effect = [[{'uniqueId': subject_for_user('41'), 'results': []}]]
    client.remove_nodes.side_effect = BackendHTTPError(500)
    with pytest.raises(BackendHTTPError):
        await rebuild_envsuperusers(client, {'42'})
    client.delete_group.assert_not_awaited()
    client.create_group.assert_not_awaited()


async def test_group_delete_failure_is_not_treated_as_missing():
    client = backend()
    client.delete_group.side_effect = BackendHTTPError(403)
    with pytest.raises(BackendHTTPError):
        await rebuild_envsuperusers(client, {'42'})
    client.create_group.assert_not_awaited()


@pytest.mark.parametrize('reserved_exists', [False, True])
async def test_rebuild_removes_indirect_group_references_exactly(reserved_exists):
    client = backend()
    group = ENV_SUPERUSERS_GROUP
    old_user = subject_for_user('41')
    current_user = subject_for_user('42')
    parent = PermissionNode('group.' + group, type='inheritance')
    contextual = PermissionNode('GROUP.' + group.upper(), value=False, expiry=123456,
                               contexts=ContextSet.from_dict({'server': 'a'}), type='inheritance')
    keep = PermissionNode('manual.keep', type='permission')
    # Even a special-looking non-inheritance node must not be selected.
    other_type = PermissionNode('group.' + group, type='permission')
    state = {
        ('user', old_user): [parent, keep],
        ('user', current_user): [parent],
        ('group', 'admin'): [parent, contextual, keep, other_type],
        ('group', group): [PermissionNode('luckperms.*', type='permission')],
    }
    client.list_groups.return_value = ['admin', *([group] if reserved_exists else [])]
    client.search_users.side_effect = [[{'uniqueId': old_user, 'results': []}], [],
                                      [{'uniqueId': current_user, 'results': []}]]
    async def get_nodes(kind, subject):
        return list(state[(kind, subject)])
    async def remove_nodes(kind, subject, selected):
        state[(kind, subject)] = [n for n in state[(kind, subject)] if n not in selected]
    client.get_nodes.side_effect = get_nodes
    client.remove_nodes.side_effect = remove_nodes
    if not reserved_exists:
        client.delete_group.side_effect = BackendHTTPError(404)
    await rebuild_envsuperusers(client, {'42'})
    assert state[('user', old_user)] == [keep]
    assert state[('group', 'admin')] == [keep, other_type]
    assert client.remove_nodes.await_args_list[1].args == ('group', 'admin', [parent, contextual])
    assert client.remove_nodes.await_args_list[1].args[2][1] is contextual
    assert client.add_nodes.await_args_list[-1].args == ('user', current_user, [PermissionNode('group.' + group)])
    calls = [c[0] for c in client.mock_calls]
    assert max(i for i, call in enumerate(calls) if call == 'remove_nodes') < calls.index('delete_group')


@pytest.mark.parametrize('operation', ['list_groups', 'get_nodes', 'remove_nodes'])
async def test_group_reference_cleanup_errors_abort_rebuild(operation):
    client = backend()
    parent = PermissionNode('group.' + ENV_SUPERUSERS_GROUP, type='inheritance')
    client.list_groups.return_value = ['admin']
    client.get_nodes.side_effect = None
    client.get_nodes.return_value = [parent]
    getattr(client, operation).side_effect = BackendHTTPError(500)
    with pytest.raises(BackendHTTPError):
        await rebuild_envsuperusers(client, {'42'})
    client.delete_group.assert_not_awaited()
    client.create_group.assert_not_awaited()
    client.add_nodes.assert_not_awaited()


async def test_group_reference_not_removed_aborts_rebuild():
    client = backend()
    parent = PermissionNode('group.' + ENV_SUPERUSERS_GROUP, type='inheritance')
    client.list_groups.return_value = ['admin']
    client.get_nodes.side_effect = None
    client.get_nodes.return_value = [parent]
    with pytest.raises(RuntimeError, match='group references'):
        await rebuild_envsuperusers(client, {'42'})
    client.remove_nodes.assert_awaited_once_with('group', 'admin', [parent])
    client.delete_group.assert_not_awaited()
    client.create_group.assert_not_awaited()
