"""Reserved group synchronization tests, not a local permission evaluator."""
from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_onebot_luckperms.bootstrap import (
    ENV_SUPERUSERS_GROUP as GROUP, configured_subjects, sync_envsuperusers,
)
from nonebot_plugin_onebot_luckperms.adapter.identity import subject_for_user
from nonebot_plugin_onebot_luckperms.backend import BackendHTTPError, PermissionNode

INHERITANCE = "group." + GROUP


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
    """Mock used by fault tests: one leaver, then the final membership check."""
    client = AsyncMock()
    client.list_groups.return_value = []
    groupnode = PermissionNode('luckperms.*', type='permission')
    parent = PermissionNode(INHERITANCE, type='inheritance')

    async def nodes(kind, subject):
        return [groupnode] if kind == 'group' else [parent]

    client.get_nodes.side_effect = nodes
    client.search_users.side_effect = [[{'uniqueId': subject_for_user('41'), 'results': []}], []]
    return client


class FakeBackend:
    """Stateful official REST model. Deliberately has no delete_group: the group
    must survive every sync, so an attempt to delete it fails loudly."""

    def __init__(self, groups, holders):
        self.groups = list(groups)
        self.holders = {(kind, subject): list(nodes) for (kind, subject), nodes in holders.items()}
        self.calls = []

    async def list_groups(self):
        self.calls.append('list_groups')
        return list(self.groups)

    async def get_group(self, name):
        self.calls.append('get_group')
        if name not in self.groups:
            raise BackendHTTPError(404)
        return {'name': name}

    async def create_group(self, name):
        self.calls.append('create_group')
        self.groups.append(name)
        return {'name': name}

    async def get_nodes(self, kind, subject):
        return list(self.holders.get((kind, subject), []))

    async def add_nodes(self, kind, subject, nodes, *args, **kwargs):
        self.calls.append('add_nodes')
        holder = self.holders.setdefault((kind, subject), [])
        for node in nodes:
            # Official REST infers the node type from the key when none is supplied;
            # without that, a group.<name> write would not read back as inheritance.
            stored = node if node.type is not None else PermissionNode(
                node.key, node.value, node.expiry, node.contexts,
                'inheritance' if node.key.lower().startswith('group.') else 'permission')
            if stored.to_payload() not in [existing.to_payload() for existing in holder]:
                holder.append(stored)
        return list(nodes)

    async def remove_nodes(self, kind, subject, nodes):
        self.calls.append('remove_nodes')
        drop = [node.to_payload() for node in nodes]
        holder = self.holders.get((kind, subject), [])
        self.holders[(kind, subject)] = [node for node in holder if node.to_payload() not in drop]

    async def search_users(self, query):
        assert query.group == GROUP
        return [{'uniqueId': subject, 'results': []}
                for (kind, subject), nodes in sorted(self.holders.items())
                if kind == 'user' and any(node.type == 'inheritance' and node.key.lower() == INHERITANCE
                                          for node in nodes)]

    def group_keys(self, name=GROUP):
        return [node.key for node in self.holders.get(('group', name), [])]


async def test_sync_adds_own_permission_and_joiner():
    client = FakeBackend([GROUP], {('group', GROUP): []})
    await sync_envsuperusers(client, {'42'})
    assert client.group_keys() == ['luckperms.*']
    assert INHERITANCE in [node.key for node in client.holders[('user', subject_for_user('42'))]]
    assert 'create_group' not in client.calls


async def test_foreign_nodes_in_the_reserved_group_survive_repeated_syncs():
    """The whole point of not deleting the group: other plugins keep their grants."""
    foreign = PermissionNode('other.plugin.grant')
    client = FakeBackend([GROUP], {('group', GROUP): [foreign]})
    await sync_envsuperusers(client, {'42'})
    await sync_envsuperusers(client, {'43'})
    assert sorted(client.group_keys()) == ['luckperms.*', 'other.plugin.grant']


async def test_existing_permission_is_not_rewritten():
    client = FakeBackend([GROUP], {('group', GROUP): [PermissionNode('luckperms.*')]})
    await sync_envsuperusers(client, {'42'})
    # Only the membership write happens; the group permission is already correct.
    assert client.calls.count('add_nodes') == 1


async def test_absent_group_is_created():
    client = FakeBackend([], {})
    await sync_envsuperusers(client, {'42'})
    assert client.groups == [GROUP]
    assert client.group_keys() == ['luckperms.*']


async def test_leaver_loses_membership_but_keeps_its_other_nodes():
    leaver, keeper = subject_for_user('41'), subject_for_user('42')
    manual = PermissionNode('manual.keep')
    client = FakeBackend([GROUP], {
        ('group', GROUP): [PermissionNode('luckperms.*')],
        ('user', leaver): [PermissionNode(INHERITANCE, type='inheritance'), manual],
        ('user', keeper): [PermissionNode(INHERITANCE, type='inheritance')],
    })
    await sync_envsuperusers(client, {'42'})
    assert client.holders[('user', leaver)] == [manual]
    assert INHERITANCE in [node.key for node in client.holders[('user', keeper)]]


async def test_invalid_configuration_writes_nothing():
    client = FakeBackend([GROUP], {('group', GROUP): []})
    with pytest.raises(ValueError):
        await sync_envsuperusers(client, {'onebot:not-a-qq'})
    assert client.calls == []


async def test_foreign_group_inheritance_is_removed_and_kept_nodes_survive():
    parent = PermissionNode(INHERITANCE, type='inheritance')
    keep = PermissionNode('manual.keep')
    client = FakeBackend(['admin', GROUP], {
        ('group', 'admin'): [parent, keep],
        ('group', GROUP): [PermissionNode('luckperms.*')],
    })
    await sync_envsuperusers(client, {'42'})
    assert client.holders[('group', 'admin')] == [keep]


async def test_foreign_reference_that_survives_removal_aborts():
    parent = PermissionNode(INHERITANCE, type='inheritance')
    client = FakeBackend(['admin', GROUP], {
        ('group', 'admin'): [parent],
        ('group', GROUP): [PermissionNode('luckperms.*')],
    })
    client.remove_nodes = AsyncMock()  # Removal silently does nothing.
    with pytest.raises(RuntimeError, match='group references'):
        await sync_envsuperusers(client, {'42'})


@pytest.mark.parametrize('failure', ['list_groups', 'get_nodes', 'remove_nodes', 'add_nodes'])
async def test_backend_errors_abort_without_claiming_success(failure):
    client = FakeBackend(['admin', GROUP], {
        ('group', 'admin'): [PermissionNode(INHERITANCE, type='inheritance')],
        ('group', GROUP): [PermissionNode('luckperms.*')],
    })
    setattr(client, failure, AsyncMock(side_effect=BackendHTTPError(500)))
    with pytest.raises(BackendHTTPError):
        await sync_envsuperusers(client, {'42'})
