"""Opt-in acceptance against an ISOLATED, already running official server.

No Docker/Java/download bootstrap and no fake permission server live here.
REST reference: LuckPerms/rest-api @ 5ca1495e522d11f17d74d823ec32b93a9716460d,
https://github.com/LuckPerms/rest-api/blob/5ca1495e522d11f17d74d823ec32b93a9716460d/src/main/resources/luckperms-openapi.yml
UserController at that revision calls savePlayerData for POST /user, NOT
saveUser. Its getUniqueUsers list is NOT an identity directory. SQL evidence:
https://github.com/LuckPerms/LuckPerms/blob/691a87b5ea32378db4d54cf51467ccaea9d67cf7/common/src/main/java/me/lucko/luckperms/common/storage/implementation/sql/SqlStorage.java

Calculation reference: LuckPerms @ 691a87b5ea32378db4d54cf51467ccaea9d67cf7:
* common/.../config/ConfigKeys.java: apply-wildcards=true;
  context-satisfy-mode=at-least-one-value-per-key;
  inheritance-traversal-algorithm=depth-first-pre-order;
  post-traversal-inheritance-sort=false, group-weight={}.
* common/.../inheritance/InheritanceComparator.java: descending sibling weight.
* common/.../inheritance/InheritanceGraph.java: sort successors, then traverse.
* common/.../model/PermissionHolder.java: export putIfAbsent; load/audit expiry
  and node mutations invalidate official cached data.
* api/.../context/ContextSatisfyMode.java: distinct keys AND, same-key values OR.
* common/.../calculator/processor/DirectProcessor.java: exact value lookup;
  common/.../calculator/processor/WildcardProcessor.java: dotted wildcards.

Use official Standalone with the above default calculation settings, an empty
(non-granting) default group, and SQL/H2 storage for the identity-storage test.
Configuration differences must be investigated, not reinterpreted as Python
rules. These tests do not detect/prove the deployed artifact's provenance; the
operator must provision the pinned official implementation, never a substitute.

Required env: OBLP_INTEGRATION_URL, OBLP_INTEGRATION_API_KEY,
OBLP_INTEGRATION_ALLOW_WRITES=1. No fallback to application/production config.
Missing settings SKIP and mean REAL SEMANTICS HAVE NOT BEEN VERIFIED.
"""
from __future__ import annotations

import asyncio
import os
import socket
import time
from dataclasses import dataclass, field
from uuid import uuid4

import aiohttp
import pytest
import pytest_asyncio
from tests.official.harness import configuration, EntityLedger

from nonebot_plugin_onebot_luckperms.backend import (
    BackendError, BackendHTTPError, ContextSet, DEFAULT_QUERY_FLAGS, LuckPermsClient,
    PermissionNode, QueryOptions, SearchQuery,
)
from nonebot_plugin_onebot_luckperms.adapter.identity import (
    IDENTITY_META_KEYS, identity_nodes, read_identity, subject_for_user,
)
from nonebot_plugin_onebot_luckperms.core.holders import find_node_holders
from nonebot_plugin_onebot_luckperms.core.defaults import sync_default_nodes
from nonebot_plugin_onebot_luckperms.core.registry import NodeRegistry, register_node


@dataclass
class OfficialSandbox:
    client: LuckPermsClient
    wire: aiohttp.ClientSession
    url: str
    subject: str
    username: str
    prefix: str
    ledger: EntityLedger = field(default_factory=EntityLedger)

    async def raw(self, method, path, *, payload=None, params=None, status=200):
        # Independent real HTTP oracle: no client private methods or mocks.
        async with self.wire.request(
            method, self.url + path, json=payload, params=params,
            allow_redirects=False,
        ) as response:
            if response.status != status:
                pytest.fail(f"Official REST oracle HTTP {response.status}; expected {status}")
            if status == 404:
                return None  # official lookup 404 is an empty response
            return await response.json()

    async def group(self, suffix):
        name = self.prefix + suffix  # official group-name pattern [a-z0-9]+
        assert name != "default" and len(name) <= 36
        with pytest.raises(BackendHTTPError) as missing:
            await self.client.get_group(name)
        assert missing.value.status == 404
        # Register BEFORE write, so a response lost after commit is cleaned too.
        self.ledger.track_group(name)
        await self.client.create_group(name)
        return name

    def node(self, suffix, **kwargs):
        return PermissionNode(f"{self.prefix}.{suffix}", **kwargs)

    async def expect(self, permission, result, *, options=None, kind="user", subject=None):
        options = options or QueryOptions()
        subject = subject or self.subject
        decision = await self.client.check(subject, permission, options, kind=kind)
        oracle = await self.raw(
            "POST", f"/{kind}/{subject}/permission-check",
            payload={"permission": permission, "queryOptions": options.to_payload()},
        )
        assert decision.result == oracle["result"] == result
        assert decision.allowed is (result == "true")
        if oracle.get("node") is not None:
            assert decision.node == PermissionNode.from_payload(oracle["node"])
        else:
            assert decision.node is None
        return decision

    async def remove_exact(self, kind, subject, wanted):
        matches = [n for n in await self.client.get_nodes(kind, subject)
                   if n.to_payload() == wanted.to_payload()]
        assert len(matches) == 1, "Remove must select one complete official node"
        await self.client.remove_nodes(kind, subject, matches)


@pytest_asyncio.fixture
async def official():
    settings = configuration()
    url, key = settings["OBLP_INTEGRATION_URL"], settings["OBLP_INTEGRATION_API_KEY"]
    client = LuckPermsClient(url, api_key=key, timeout=10.0)
    # Construction validates URL; never print URL, key or remote error bodies.
    wire = aiohttp.ClientSession(
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        timeout=aiohttp.ClientTimeout(total=10), trust_env=False,
        cookie_jar=aiohttp.DummyCookieJar(),
    )
    wire._retry_connection = False  # no automatic write replay
    sandbox = OfficialSandbox(client, wire, url.rstrip("/"), str(uuid4()),
                              "ob" + uuid4().hex[:14], "oblp" + uuid4().hex[:20])
    try:
        assert (await client.health())["healthy"] is True
        await sandbox.raw("GET", "/user/lookup", params={"uniqueId": sandbox.subject}, status=404)
        await sandbox.raw("GET", "/user/lookup", params={"username": sandbox.username}, status=404)
        sandbox.ledger.track_user(sandbox.subject)
        result = await client.create_user(sandbox.subject, sandbox.username)
        assert "CLEAN_INSERT" in result["outcomes"]
        yield sandbox
    finally:
        await sandbox.ledger.cleanup(client, closers=[("REST", client.close), ("oracle", wire.close)])


async def test_create_user_is_identity_mapping_not_permission_storage(official, record_property):
    s = official
    lookup = await s.raw("GET", "/user/lookup", params={"uniqueId": s.subject})
    assert lookup == {"uniqueId": s.subject, "username": s.username}
    # Pinned SQL getUniqueUsers selects DISTINCT uuid from user_permissions,
    # while create_user inserts players only. Do this BEFORE GET/loadUser.
    listed = await s.client.list_users()
    record_property("create_user_in_permission_uuid_list", s.subject in listed)
    assert s.subject not in listed, "POST /user must not be mistaken for permission-data creation (SQL/H2 profile)"
    user = await s.client.get_user(s.subject)
    assert user["uniqueId"] == s.subject
    nodes = await s.client.get_nodes("user", s.subject)
    assert all(n.key == "group.default" for n in nodes)
    group = await s.group("identity")
    parent = PermissionNode(f"group.{group}")
    await s.client.add_nodes("user", s.subject, [parent])
    assert s.subject in await s.client.list_users()
    found = await s.client.search_users(SearchQuery(group=group))
    assert [r["uniqueId"] for r in found] == [s.subject]
    assert any(n["key"] == parent.key for n in found[0]["results"])
    await s.remove_exact("user", s.subject, parent)
    assert await s.client.search_users(SearchQuery(group=group)) == []
    # No assertion that a default-only user remains in permission UUID list.


async def test_inheritance_two_groups_and_multivalued_context(official):
    s = official
    root, child = await s.group("root"), await s.group("child")
    ctx_a = ContextSet.from_dict({"group_id": "1001"})
    ctx_b = ContextSet.from_dict({"group_id": "1002"})
    inherited = s.node("inherited")
    await s.client.add_nodes("group", root, [inherited])
    await s.expect(inherited.key, "true", kind="group", subject=root)
    await s.client.add_nodes("group", child, [PermissionNode(f"group.{root}")])
    await s.client.add_nodes("user", s.subject, [PermissionNode(f"group.{child}", contexts=ctx_a)])
    await s.expect(inherited.key, "true", options=QueryOptions(contexts=ctx_a))
    await s.expect(inherited.key, "undefined", options=QueryOptions(contexts=ctx_b))
    await s.expect(inherited.key, "undefined", options=QueryOptions(contexts=ctx_a, flags=tuple(f for f in DEFAULT_QUERY_FLAGS if f != "resolve_inheritance")))
    multi = ContextSet.from_pairs([
        {"key": "group_id", "value": "1001"}, {"key": "group_id", "value": "1002"},
        {"key": "platform", "value": "onebot_v11"},
    ])
    node = s.node("multivalued", contexts=multi)
    await s.client.add_nodes("user", s.subject, [node])
    stored = [n for n in await s.client.get_nodes("user", s.subject) if n.key == node.key]
    assert len(stored) == 1 and stored[0].contexts == multi
    for group_id in ("1001", "1002"):
        contexts = ContextSet.from_dict({"group_id": group_id, "platform": "onebot_v11"})
        await s.expect(node.key, "true", options=QueryOptions(contexts=contexts))
    both = multi.with_context("unrelated", "value")
    await s.expect(node.key, "true", options=QueryOptions(contexts=both))
    await s.expect(node.key, "undefined", options=QueryOptions(contexts=ctx_a))
    wrong = ContextSet.from_dict({"group_id": "1003", "platform": "onebot_v11"})
    await s.expect(node.key, "undefined", options=QueryOptions(contexts=wrong))


async def test_wildcard_exact_deny_and_undefined(official):
    s = official
    wildcard, deny = s.node("commands.*"), s.node("commands.ban", value=False)
    await s.client.add_nodes("user", s.subject, [wildcard, deny])
    decision = await s.expect(deny.key, "false")
    assert decision.node.key == deny.key
    decision = await s.expect(f"{s.prefix}.commands.kick", "true")
    assert decision.node.key == wildcard.key
    await s.expect(f"{s.prefix}.unassigned", "undefined")
    await s.remove_exact("user", s.subject, deny)
    await s.expect(deny.key, "true")  # wildcard now supplies the decision


async def test_weight_conflicts_follow_official_sibling_order_not_blanket_deny(official):
    s = official
    low, high = await s.group("low"), await s.group("high")
    allow, deny = s.node("weighted"), s.node("weighted", value=False)
    await s.client.add_nodes("group", low, [PermissionNode("weight.10"), deny])
    await s.client.add_nodes("group", high, [PermissionNode("weight.20"), allow])
    assert (await s.client.get_group(low))["weight"] == 10
    assert (await s.client.get_group(high))["weight"] == 20
    await s.client.add_nodes("user", s.subject, [PermissionNode(f"group.{low}"), PermissionNode(f"group.{high}")])
    await s.expect(allow.key, "true")  # low-priority deny is not absolute
    await s.remove_exact("group", high, allow)
    await s.remove_exact("group", low, deny)
    await s.client.add_nodes("group", high, [deny])
    await s.client.add_nodes("group", low, [allow])
    await s.expect(allow.key, "false")
    # DFS priority is not a global 'largest weight anywhere in graph' sort.
    ancestor = await s.group("ancestor")
    graph_node = s.node("traversal")
    await s.client.add_nodes("group", ancestor, [PermissionNode("weight.1000"), PermissionNode(graph_node.key, value=False)])
    await s.client.add_nodes("group", low, [PermissionNode(f"group.{ancestor}")])
    await s.client.add_nodes("group", high, [graph_node])
    await s.expect(graph_node.key, "true")


async def test_temporary_expiry_and_exact_revocation_have_no_python_stale_cache(official):
    s = official
    expiry = int(time.time()) + 20  # allow real HTTP round trips; epoch seconds
    temporary = s.node("temporary", expiry=expiry)
    permanent = s.node("revoke")
    sentinel = s.node("untouched")
    await s.client.add_nodes("user", s.subject, [temporary, permanent, sentinel])
    assert any(n.expiry == expiry and n.key == temporary.key
               for n in await s.client.get_nodes("user", s.subject))
    await s.expect(temporary.key, "true")
    await s.expect(permanent.key, "true")
    await s.client.remove_nodes("user", s.subject, [])  # must not clear anything
    await s.expect(sentinel.key, "true")
    await s.remove_exact("user", s.subject, permanent)
    await s.expect(permanent.key, "undefined")  # same Python client, immediate reread
    await s.expect(sentinel.key, "true")
    await asyncio.sleep(max(0, expiry + 1 - time.time()))
    # Official loading audits temporary nodes; permit bounded scheduler/storage
    # delay, not Python expiry calculation or a local cache reset workaround.
    deadline = time.monotonic() + 15
    while True:
        decision = await s.client.check(s.subject, temporary.key, QueryOptions())
        if decision.result == "undefined":
            break
        assert decision.result == "true"
        if time.monotonic() >= deadline:
            pytest.fail("Official temporary permission remained true after bounded expiry grace")
        await asyncio.sleep(0.25)
    await s.expect(temporary.key, "undefined")
    await s.expect(sentinel.key, "true")


async def test_envsuperusers_reserved_group_rebuild_revokes_removed_members(official):
    configuration('OBLP_INTEGRATION_ALLOW_BUILTIN_RESET')
    from nonebot_plugin_onebot_luckperms.bootstrap import ENV_SUPERUSERS_GROUP, rebuild_envsuperusers
    from nonebot_plugin_onebot_luckperms.adapter.identity import subject_for_user
    from tests.official.builtin import builtin_preflight, ExactBootstrapClient
    s = official
    ids = [str(int(uuid4().hex[:16], 16)) for _ in range(3)]
    subjects = [subject_for_user(i) for i in ids]
    group = ENV_SUPERUSERS_GROUP
    # Preflight is read-only; unknown business objects forbid any reset mutation.
    await builtin_preflight(s.client, users=s.ledger.users, groups=s.ledger.groups)
    with pytest.raises(BackendHTTPError) as missing:
        await s.client.get_group(group)
    assert missing.value.status == 404
    for subject in subjects:
        assert await s.raw('GET', '/user/lookup', params={'uniqueId': subject}, status=404) is None
    for subject in subjects:
        s.ledger.track_user(subject)
    s.ledger.track_reserved_group(group)
    guarded = ExactBootstrapClient(s.client, set(s.ledger.users), set(s.ledger.groups), group)
    async def rebuild(values):
        # Recheck the exclusive DB allow-list immediately before each reset.
        await builtin_preflight(s.client, users=s.ledger.users, groups=s.ledger.groups)
        guarded.groups = set(s.ledger.groups)
        await rebuild_envsuperusers(guarded, values)
    await rebuild({ids[0], 'onebot:' + ids[1]})
    for subject in subjects[:2]:
        await s.expect('luckperms.help', 'true', subject=subject)
    manual = PermissionNode('manual.keep')
    await s.client.add_nodes('user', subjects[0], [manual])
    await rebuild({ids[1], ids[2]})
    await s.expect('luckperms.help', 'undefined', subject=subjects[0])
    await s.expect(manual.key, 'true', subject=subjects[0])
    for subject in subjects[1:]:
        for contexts in (ContextSet(), ContextSet.from_dict({'group_id': '1001', 'role': 'member'})):
            await s.expect('luckperms.help', 'true', subject=subject, options=QueryOptions(contexts=contexts))
    indirect = await s.group('indirect')
    await s.client.add_nodes('group', indirect, [PermissionNode('group.' + group)])
    await s.client.add_nodes('user', s.subject, [PermissionNode('group.' + indirect)])
    await s.expect('luckperms.help', 'true')
    await rebuild(set())
    await s.expect('luckperms.help', 'undefined')
    assert not any(n.key.lower() == 'group.' + group for n in await s.client.get_nodes('group', indirect))
    assert await s.client.search_users(SearchQuery(group=group)) == []
    for subject in subjects:
        await s.expect('luckperms.help', 'undefined', subject=subject)


async def test_search_scans_stored_nodes_only_not_effective_permissions(official):
    """Holder scans must stay stored-node scans: inheritance and wildcards vanish."""
    s = official
    group = await s.group("scan")
    holder = s.node("scan")
    await s.client.add_nodes("group", group, [holder])
    await s.client.add_nodes("user", s.subject, [PermissionNode(f"group.{group}")])
    await s.expect(holder.key, "true")  # effective: allowed through the group
    # Stored-node reality: the user holds nothing directly.
    assert await s.client.search_users(SearchQuery(key=holder.key)) == []
    groups = await s.client.search_groups(SearchQuery(key=holder.key))
    assert [item["name"] for item in groups] == [group]
    assert [node.key for node in (PermissionNode.from_payload(n) for n in groups[0]["results"])] == [holder.key]
    report = await find_node_holders(s.client, holder.key)
    assert report.users == {} and list(report.groups) == [group]
    assert report.subjects == (s.subject,)
    assert report.requests == 3  # two searches plus one member lookup per group
    # A wildcard grants the key while no stored node ever carries it.
    wildcard = PermissionNode(f"{s.prefix}.*")
    await s.client.add_nodes("user", s.subject, [wildcard])
    await s.expect(f"{s.prefix}.anything", "true")
    assert await s.client.search_users(SearchQuery(key=f"{s.prefix}.anything")) == []
    assert [item["uniqueId"] for item in await s.client.search_users(SearchQuery(key=wildcard.key))] == [s.subject]


async def test_identity_meta_is_direct_only_while_resolved_meta_inherits(official, record_property):
    """Why identity is read from nodes: GET /user's metadata is inheritance-aware."""
    s = official
    user_id = str(int(uuid4().hex[:16], 16))
    subject = subject_for_user(user_id)
    s.ledger.track_user(subject)
    await s.client.add_nodes("user", subject, list(identity_nodes(user_id)))
    stored = await s.client.get_nodes("user", subject)
    assert read_identity(subject, stored) == ("onebot_v11", user_id)
    # A group-level meta node must never be mistaken for the member's identity.
    group = await s.group("metaleak")
    await s.client.add_nodes("group", group, [PermissionNode("meta.leak.1", type="meta")])
    await s.client.add_nodes("user", subject, [PermissionNode(f"group.{group}")])
    stored = await s.client.get_nodes("user", subject)
    assert all(node.key != "meta.leak.1" for node in stored)
    assert read_identity(subject, stored) == ("onebot_v11", user_id)
    resolved = (await s.client.get_user(subject))["metadata"]["meta"]
    record_property("resolved_meta", sorted(resolved))
    # User#getCachedData().getMetaData() resolves across inheritance, so the
    # group value is visible here and identity reads must never use this map.
    assert resolved.get("leak") == "1"


async def test_meta_identity_search_returns_the_exact_stored_node(official, record_property):
    """metaKey search must round-trip the two-segment key our reader relies on."""
    s = official
    user_id = str(int(uuid4().hex[:16], 16))
    subject = subject_for_user(user_id)
    s.ledger.track_user(subject)
    await s.client.add_nodes("user", subject, list(identity_nodes(user_id)))
    merged = []
    for meta_key in IDENTITY_META_KEYS:
        found = [item for item in await s.client.search_users(SearchQuery(meta_key=meta_key))
                 if item["uniqueId"] == subject]
        assert len(found) == 1
        keys = [node["key"] for node in found[0]["results"]]
        record_property(f"meta_{meta_key}", keys)
        # Exactly meta.<key>.<value>: a third segment would make the split rule
        # load-bearing, which is why identity values may never contain a dot.
        assert len(keys) == 1 and keys[0].count(".") == 2
        merged.extend(PermissionNode.from_payload(node) for node in found[0]["results"])
    assert read_identity(subject, merged) == ("onebot_v11", user_id)


async def test_real_transport_disconnect_is_error_not_cached_allow(official):
    s = official
    node = s.node("disconnect")
    await s.client.add_nodes("user", s.subject, [node])
    await s.expect(node.key, "true")
    # Reserve a real local TCP port with no listening socket; no permission
    # server is implemented and the official process is never stopped.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        disconnected = LuckPermsClient(f"http://127.0.0.1:{port}", timeout=1.0)
        try:
            with pytest.raises(BackendError):
                await disconnected.check(s.subject, node.key, QueryOptions())
        finally:
            await disconnected.close()
    await s.expect(node.key, "true")


async def test_declared_default_node_is_granted_in_the_default_group(official):
    """A default=True declaration becomes a real grant, not only metadata.

    The registry records intent; sync_default_nodes mirrors it into the official
    default group, which every user inherits automatically. The control node
    proves the sync grants what was declared, not whatever it happens to see.
    """
    s = official
    probe = "test.official.default." + uuid4().hex
    control = "test.official.control." + uuid4().hex
    granted, denied = PermissionNode(probe), PermissionNode(control)
    registry = dict(NodeRegistry._nodes)
    try:
        register_node(probe, "default grant probe", default=True)
        register_node(control, "non-default control", default=False)
        assert probe in await sync_default_nodes(s.client)
        stored = await s.client.get_nodes("group", "default")
        assert any(node.to_payload() == granted.to_payload() for node in stored)
        assert not any(node.key == control for node in stored)

        # A user created afterwards inherits it with no individual node of its own.
        inherit = str(uuid4())
        s.ledger.track_user(inherit)
        created = await s.client.create_user(inherit, "ob" + uuid4().hex[:14])
        assert "CLEAN_INSERT" in created["outcomes"]
        assert (await s.client.check(inherit, probe, QueryOptions())).result == "true"
        assert (await s.client.check(inherit, control, QueryOptions())).result == "undefined"
    finally:
        # Restore both sides: the shared registry and the shared default group.
        NodeRegistry._nodes.clear()
        NodeRegistry._nodes.update(registry)
        stored = await s.client.get_nodes("group", "default")
        exact = [node for node in stored
                 if node.to_payload() in (granted.to_payload(), denied.to_payload())]
        if exact:
            await s.client.remove_nodes("group", "default", exact)
