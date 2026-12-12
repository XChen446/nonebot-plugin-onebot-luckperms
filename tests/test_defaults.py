"""Declared defaults reach LuckPerms, and nothing else moves."""
from unittest.mock import AsyncMock, Mock

import pytest

from nonebot_plugin_onebot_luckperms.backend.models import ContextSet, PermissionNode
from nonebot_plugin_onebot_luckperms.core.defaults import DEFAULT_GROUP, sync_default_nodes
from nonebot_plugin_onebot_luckperms.core.registry import NodeRegistry, register_node


@pytest.fixture(autouse=True)
def reset_registry():
    NodeRegistry._nodes.clear()
    yield
    NodeRegistry._nodes.clear()


def group_client(stored):
    """A client whose default-group reads reflect what writes actually stored."""
    client = Mock()

    async def get_nodes(kind, subject):
        assert (kind, subject) == ("group", DEFAULT_GROUP)
        return list(stored)

    async def add_nodes(kind, subject, nodes, *args, **kwargs):
        assert (kind, subject) == ("group", DEFAULT_GROUP)
        stored.extend(nodes)
        return list(nodes)

    client.get_nodes = AsyncMock(side_effect=get_nodes)
    client.add_nodes = AsyncMock(side_effect=add_nodes)
    return client


async def test_no_declaration_reads_and_writes_nothing():
    register_node("plugin.x", "no grant")
    client = Mock()
    client.get_nodes = AsyncMock()
    client.add_nodes = AsyncMock()
    assert await sync_default_nodes(client) == ()
    client.get_nodes.assert_not_awaited()
    client.add_nodes.assert_not_awaited()


async def test_declared_nodes_are_granted_in_the_default_group():
    register_node("plugin.a", default=True)
    register_node("plugin.b", default=True, contexts=ContextSet.from_dict({"tenant": "t"}))
    stored = []
    client = group_client(stored)
    assert await sync_default_nodes(client) == ("plugin.a", "plugin.b")
    client.add_nodes.assert_awaited_once()
    assert [node.key for node in stored] == ["plugin.a", "plugin.b"]
    assert stored[1].contexts.to_pairs() == [{"key": "tenant", "value": "t"}]


async def test_existing_grant_is_not_rewritten():
    register_node("plugin.a", default=True)
    client = group_client([PermissionNode("plugin.a")])
    assert await sync_default_nodes(client) == ("plugin.a",)
    client.add_nodes.assert_not_awaited()


async def test_unapplied_grant_aborts_startup():
    register_node("plugin.a", default=True)
    client = Mock()
    client.get_nodes = AsyncMock(return_value=[])
    client.add_nodes = AsyncMock(return_value=[])
    with pytest.raises(RuntimeError, match="plugin.a"):
        await sync_default_nodes(client)


async def test_deliberately_disabled_grant_is_not_overwritten():
    register_node("plugin.a", default=True)
    client = group_client([PermissionNode("plugin.a", False)])
    assert await sync_default_nodes(client) == ("plugin.a",)
    client.add_nodes.assert_not_awaited()
