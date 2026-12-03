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

from nonebot_plugin_onebot_luckperms.backend import (
    BackendError, BackendHTTPError, ContextSet, DEFAULT_QUERY_FLAGS, LuckPermsClient,
    PermissionNode, QueryOptions,
)


@dataclass
class OfficialSandbox:
    client: LuckPermsClient
    wire: aiohttp.ClientSession
    url: str
    subject: str
    username: str
    prefix: str
    groups: list[str] = field(default_factory=list)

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
        self.groups.append(name)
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
    url = os.environ.get("OBLP_INTEGRATION_URL", "").strip()
    key = os.environ.get("OBLP_INTEGRATION_API_KEY", "").strip()
    if not url or not key or os.environ.get("OBLP_INTEGRATION_ALLOW_WRITES") != "1":
        pytest.skip("Real official backend NOT run: require OBLP_INTEGRATION_URL/API_KEY and ALLOW_WRITES=1")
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
    owns_user = False
    try:
        assert (await client.health())["healthy"] is True
        await sandbox.raw("GET", "/user/lookup", params={"uniqueId": sandbox.subject}, status=404)
        await sandbox.raw("GET", "/user/lookup", params={"username": sandbox.username}, status=404)
        owns_user = True
        result = await client.create_user(sandbox.subject, sandbox.username)
        assert "CLEAN_INSERT" in result["outcomes"]
        yield sandbox
    finally:
        # Only our exact random UUID / names, never enumeration/bulk/default.
        # All cleanup attempts run even when another cleanup operation fails.
        failures = []
        if owns_user:
            try:
                await client.delete_user(sandbox.subject)
            except BackendHTTPError as exc:
                if exc.status != 404:
                    failures.append(f"user {sandbox.subject}: HTTP {exc.status}")
            except Exception as exc:
                failures.append(f"user {sandbox.subject}: {type(exc).__name__}")
        for name in reversed(sandbox.groups):
            assert name != "default" and len(name) <= 36 and name.startswith(sandbox.prefix)
            try:
                await client.delete_group(name)
            except BackendHTTPError as exc:
                if exc.status != 404:
                    failures.append(f"group {name}: HTTP {exc.status}")
            except Exception as exc:
                failures.append(f"group {name}: {type(exc).__name__}")
        await client.close()
        await wire.close()
        if failures:
            pytest.fail("Exact sandbox cleanup failed; inspect isolated backend: " + "; ".join(failures))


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
    found = await s.client.search_users(group=group)
    assert [r["uniqueId"] for r in found] == [s.subject]
    assert any(n["key"] == parent.key for n in found[0]["results"])
    await s.remove_exact("user", s.subject, parent)
    assert await s.client.search_users(group=group) == []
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
    if os.environ.get('OBLP_INTEGRATION_ALLOW_BUILTIN_RESET') != '1':
        pytest.skip('Reserved group destructive acceptance requires ALLOW_BUILTIN_RESET=1')
    from nonebot_plugin_onebot_luckperms.bootstrap import ENV_SUPERUSERS_GROUP, rebuild_envsuperusers
    from nonebot_plugin_onebot_luckperms.adapter.identity import subject_for_user
    s = official
    ids = [str(int(uuid4().hex[:16], 16)) for _ in range(3)]
    subjects = [subject_for_user(i) for i in ids]
    group = ENV_SUPERUSERS_GROUP
    # Never destroy an existing reserved group in an arbitrary integration target.
    with pytest.raises(BackendHTTPError) as missing:
        await s.client.get_group(group)
    assert missing.value.status == 404
    for subject in subjects:
        assert await s.raw('GET', '/user/lookup', params={'uniqueId': subject}, status=404) is None
    try:
        await rebuild_envsuperusers(s.client, {ids[0], 'onebot:' + ids[1]})
        for subject in subjects[:2]:
            await s.expect('luckperms.help', 'true', subject=subject)
        # Manual direct permission must survive removal from the environment list.
        manual = PermissionNode('manual.keep')
        await s.client.add_nodes('user', subjects[0], [manual])
        await rebuild_envsuperusers(s.client, {ids[1], ids[2]})
        await s.expect('luckperms.help', 'undefined', subject=subjects[0])
        await s.expect(manual.key, 'true', subject=subjects[0])
        for subject in subjects[1:]:
            for contexts in (ContextSet(), ContextSet.from_dict({'group_id': '1001', 'role': 'member'})):
                await s.expect('luckperms.help', 'true', subject=subject, options=QueryOptions(contexts=contexts))
        # External writers can leave indirect group references. They must not
        # restore management grants when the same reserved name is recreated.
        indirect = await s.group('indirect')
        await s.client.add_nodes('group', indirect, [PermissionNode('group.' + group)])
        await s.client.add_nodes('user', s.subject, [PermissionNode('group.' + indirect)])
        await s.expect('luckperms.help', 'true')
        await rebuild_envsuperusers(s.client, set())
        await s.expect('luckperms.help', 'undefined')
        assert not any(n.key.lower() == 'group.' + group for n in await s.client.get_nodes('group', indirect))
        assert await s.client.search_users(group=group) == []
        for subject in subjects:
            await s.expect('luckperms.help', 'undefined', subject=subject)
    finally:
        for subject in subjects:
            await s.client.delete_user(subject)
        try:
            await s.client.delete_group(group)
        except BackendHTTPError as exc:
            if exc.status != 404:
                raise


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
