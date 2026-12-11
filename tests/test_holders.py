"""Stored-node holder scans and the direct-meta identity slot.

Nothing here evaluates permissions or inheritance: the fake client only replays
official search responses, so a passing test proves composition and framing, not
server-side semantics.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_onebot_luckperms.adapter.identity import (
    IDENTITY_META_KEYS, identity_nodes, read_identity, subject_for_user,
)
from nonebot_plugin_onebot_luckperms.commands import admin
from nonebot_plugin_onebot_luckperms.core.holders import HolderReport, find_node_holders

U1 = "c1d60c50-70b5-4722-8057-87767557e50d"
U2 = "069a79f4-44e9-4726-a5be-fca90e38aaf5"
ALERT = {"key": "mc.alert", "type": "permission", "value": True,
         "context": [{"key": "group_id", "value": "1"}]}
INHERIT = {"key": "group.ops", "type": "inheritance", "value": True, "context": []}


class ScriptedSearch:
    """Exact (selector -> response) official-search client; records every call."""

    def __init__(self, users=(), groups=()):
        self.users, self.groups, self.calls = list(users), list(groups), []

    def _pick(self, script, query, kind):
        params = query.to_params()
        self.calls.append((kind, params))
        for expected, values in script:
            if expected == params:
                return values
        raise AssertionError(f"unexpected {kind} search {params}")

    async def search_users(self, query):
        return self._pick(self.users, query, "users")

    async def search_groups(self, query):
        return self._pick(self.groups, query, "groups")


def holder_client(**extra):
    return ScriptedSearch(
        users=[({"key": "mc.alert"}, [{"uniqueId": U1, "results": [ALERT]}]),
               *extra.get("users", [])],
        groups=[({"key": "mc.alert"}, [{"name": "ops", "results": [ALERT]}])],
    )


async def test_scan_splits_direct_holders_from_group_members():
    client = holder_client(users=[({"group": "ops"}, [{"uniqueId": U2, "results": [INHERIT]}])])
    report = await find_node_holders(client, "mc.alert")
    assert report.node_key == "mc.alert"
    assert list(report.users) == [U1] and list(report.groups) == ["ops"]
    assert report.members == {"ops": (U2,)}
    assert list(report.subjects) == sorted([U1, U2])
    # Two searches regardless of holder count, plus one per matching group.
    assert report.requests == 3
    assert [kind for kind, _ in client.calls] == ["users", "groups", "users"]
    assert report.users[U1][0].type == "permission"
    assert report.users[U1][0].contexts.to_dict() == {"group_id": "1"}


async def test_scan_with_no_holders_costs_two_requests():
    client = ScriptedSearch(users=[({"key": "mc.alert"}, [])], groups=[({"key": "mc.alert"}, [])])
    report = await find_node_holders(client, "mc.alert")
    assert report.subjects == () and report.requests == 2
    assert len(client.calls) == 2


@pytest.mark.parametrize("key", ["", "\n", None, 1, "a\x00b"])
async def test_scan_rejects_bad_key_before_any_request(key):
    client = ScriptedSearch()
    with pytest.raises(ValueError):
        await find_node_holders(client, key)
    assert client.calls == []


def test_holder_report_is_immutable_and_rejects_bad_input():
    report = HolderReport("mc.alert", {U1: ()}, {}, {})
    with pytest.raises(TypeError):
        report.users[U2] = ()
    with pytest.raises(ValueError):
        HolderReport("", {}, {}, {})
    with pytest.raises(ValueError):
        HolderReport("a", [U1], {}, {})


def test_identity_round_trip_and_shape():
    nodes = identity_nodes("654321")
    assert [node.key for node in nodes] == ["meta.platform.onebot_v11", "meta.userid.654321"]
    assert all(node.type == "meta" and node.value is True for node in nodes)
    assert read_identity(subject_for_user("654321"), nodes) == ("onebot_v11", "654321")
    assert IDENTITY_META_KEYS == ("platform", "userid")


def test_identity_requires_external_id_without_dots():
    for bad in ("", "1.2", "a\x00", None, 1, "uuid:" + U1):
        with pytest.raises(ValueError):
            identity_nodes(bad)
    with pytest.raises(ValueError):
        identity_nodes("654321", "one.bot_v11")


@pytest.mark.parametrize("platform,user_id", [("onebot_v11", "654321"), ("discord", "9")])
def test_identity_is_trusted_only_when_it_hashes_back(platform, user_id):
    nodes = identity_nodes(user_id, platform)
    subject = subject_for_user(user_id, platform)
    assert read_identity(subject, nodes) == (platform, user_id)
    # Same meta nodes, different subject: a foreign or stale pair is refused.
    assert read_identity(subject_for_user("999"), nodes) is None


def test_identity_needs_both_halves_and_rejects_conflicts():
    subject = subject_for_user("654321")
    platform, user_id = identity_nodes("654321")
    assert read_identity(subject, [platform]) is None
    assert read_identity(subject, [user_id]) is None
    conflict = identity_nodes("111111")[1]
    assert read_identity(subject, [platform, user_id, conflict]) is None
    # Non-identity nodes and malformed keys are ignored, not guessed at.
    other = SimpleNamespace(key="meta.prefix.x", type="meta")
    noisy = [SimpleNamespace(key="meta.userid.654321.extra", type="meta"),
             SimpleNamespace(key="mc.alert", type="permission"), other, platform, user_id]
    assert read_identity(subject, noisy) == ("onebot_v11", "654321")


def test_identity_ignores_non_meta_node_types_and_bad_subjects():
    subject = subject_for_user("654321")
    platform, user_id = identity_nodes("654321")
    spoofed = [SimpleNamespace(key=platform.key, type="permission"),
               SimpleNamespace(key=user_id.key, type="permission")]
    assert read_identity(subject, spoofed) is None
    assert read_identity("not-a-uuid", [platform, user_id]) is None


async def test_find_command_reports_holders_and_named_identities(monkeypatch):
    # The subject must genuinely be 654321's uuid5, or the self-check in
    # read_identity refuses the pair and the name never renders.
    subject = subject_for_user("654321")
    client = ScriptedSearch(
        users=[({"key": "mc.alert"}, [{"uniqueId": subject, "results": [ALERT]}]),
               ({"group": "ops"}, [{"uniqueId": U2, "results": [INHERIT]}]),
               ({"metaKey": "platform"}, [{"uniqueId": subject, "results": [
                   {"key": "meta.platform.onebot_v11", "type": "meta", "value": True, "context": []}]}]),
               ({"metaKey": "userid"}, [{"uniqueId": subject, "results": [
                   {"key": "meta.userid.654321", "type": "meta", "value": True, "context": []}]}])],
        groups=[({"key": "mc.alert"}, [{"name": "ops", "results": [ALERT]}])],
    )
    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(admin.permission_adapter, "check_permission", gate)
    monkeypatch.setattr(admin, "get_backend", lambda: client)
    matcher = SimpleNamespace(send=AsyncMock(), tracker=admin.OperationTracker())
    await admin._dispatch(None, None, matcher, ["find", "mc.alert"])
    text = matcher.send.await_args.args[0]
    assert "只覆盖已存储的直接节点与一级组成员" in text
    assert '"subject_count": 2' in text
    assert "654321" in text
    assert gate.await_args.args[2] == "luckperms.find"


async def test_find_command_requires_a_key(monkeypatch):
    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(admin.permission_adapter, "check_permission", gate)
    monkeypatch.setattr(admin, "get_backend", lambda: ScriptedSearch())
    matcher = SimpleNamespace(send=AsyncMock(), tracker=admin.OperationTracker())
    with pytest.raises(admin.CommandUsageError):
        await admin._dispatch(None, None, matcher, ["find"])
    matcher.send.assert_not_awaited()


async def test_create_user_records_identity_before_answering(monkeypatch):
    calls = []

    async def create_user(*args, **kwargs):
        calls.append(("create_user", args))
        return {"outcomes": ["CLEAN_INSERT"]}

    async def add_nodes(*args, **kwargs):
        calls.append(("add_nodes", args))
        return []

    client = SimpleNamespace(create_user=create_user, add_nodes=add_nodes,
                             get_nodes=AsyncMock(return_value=[]))
    monkeypatch.setattr(admin.permission_adapter, "check_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(admin, "get_backend", lambda: client)
    matcher = SimpleNamespace(send=AsyncMock(), tracker=admin.OperationTracker())
    await admin._dispatch(None, None, matcher, ["user", "654321", "create"])
    assert [name for name, _ in calls] == ["create_user", "add_nodes"]
    assert [node.key for node in calls[1][1][2]] == ["meta.platform.onebot_v11", "meta.userid.654321"]


async def test_create_user_with_bare_uuid_skips_identity(monkeypatch):
    calls = []

    async def create_user(*args, **kwargs):
        calls.append("create_user")
        return {"outcomes": ["CLEAN_INSERT"]}

    async def add_nodes(*args, **kwargs):
        calls.append("add_nodes")

    client = SimpleNamespace(create_user=create_user, add_nodes=add_nodes)
    monkeypatch.setattr(admin.permission_adapter, "check_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(admin, "get_backend", lambda: client)
    matcher = SimpleNamespace(send=AsyncMock(), tracker=admin.OperationTracker())
    await admin._dispatch(None, None, matcher, ["user", "uuid:" + U1, "create"])
    assert calls == ["create_user"]


async def test_create_user_refuses_identity_it_cannot_record(monkeypatch):
    created = []

    async def create_user(*args, **kwargs):
        created.append(args)

    client = SimpleNamespace(create_user=create_user, add_nodes=AsyncMock())
    monkeypatch.setattr(admin.permission_adapter, "check_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(admin, "get_backend", lambda: client)
    matcher = SimpleNamespace(send=AsyncMock(), tracker=admin.OperationTracker())
    with pytest.raises(admin.CommandUsageError):
        await admin._dispatch(None, None, matcher, ["user", "platform:onebot_v11:1.2", "create"])
    # The identity is validated before the first write, so no half-created user.
    assert created == []
    client.add_nodes.assert_not_awaited()
