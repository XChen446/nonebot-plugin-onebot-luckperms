"""Opt-in safety regressions against real official bytebin and Java/LuckPerms.

No mock fallback. Both official backend settings must already be enabled:
argument-based-command-permissions=true and required-group-membership=true.
Credentials are supplied by the invoking shell, never embedded or printed here.
Only fresh UUID holders and strict random group names are written/deleted.
"""
from contextlib import asynccontextmanager
from dataclasses import dataclass
import gzip
import json
import os
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
import pytest

from nonebot_plugin_onebot_luckperms.backend import (
    ContextSet, LuckPermsClient, PermissionNode, QueryOptions,
)
from nonebot_plugin_onebot_luckperms.editor.bridge import (
    BridgeHTTPError, EditorBridgeClient,
)


_RESERVED_KEY = "group._oblp_builtin_envsuperusers"
_SENTINEL = "test.editor.safety.sentinel"
_ALLOWED = "test.editor.safety.allowed"
_BOT = "900"
_REQUIRED_ENV = (
    "OBLP_INTEGRATION_URL", "OBLP_INTEGRATION_API_KEY",
    "OBLP_EDITOR_INTEGRATION_URL", "OBLP_EDITOR_INTEGRATION_KEY",
)


def _configuration():
    if os.environ.get("OBLP_EDITOR_SAFETY_ALLOW_WRITES") != "1":
        pytest.skip("Real official safety tests require OBLP_EDITOR_SAFETY_ALLOW_WRITES=1")
    if any(not os.environ.get(name, "").strip() for name in _REQUIRED_ENV):
        pytest.skip("Real official safety tests require configured REST/bridge URLs and keys")
    # Restrict backend writes even when a developer accidentally exports production URLs.
    for name, port in (("OBLP_INTEGRATION_URL", 18080),
                       ("OBLP_EDITOR_INTEGRATION_URL", 18081)):
        try:
            url = urlsplit(os.environ[name])
            safe = (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
                    and url.port == port and url.username is None and url.password is None
                    and not url.query and not url.fragment)
        except ValueError:
            safe = False
        assert safe, "Official safety tests only permit localhost REST:18080 / bridge:18081"


@dataclass
class _Run:
    rest: LuckPermsClient
    bridge: EditorBridgeClient
    owner: str
    other_owner: str
    target: str
    group: str
    ctx: ContextSet

    async def session(self, owner=None):
        return await self.bridge.create_session(
            owner or self.owner, _BOT, self.ctx, {"type": "user", "id": self.target},
            (_ALLOWED,),
        )

    async def state(self):
        """Full direct-node readback, not an effective-permission-only check."""
        result = {}
        for kind, subject in (("user", self.owner), ("user", self.other_owner),
                              ("user", self.target), ("group", self.group)):
            result[(kind, subject)] = frozenset(await self.rest.get_nodes(kind, subject))
        assert any(n.key == _SENTINEL and n.value for n in result[("user", self.target)])
        return result

    async def rejected(self, session_id, code, status=403, owner=None):
        before = await self.state()
        with pytest.raises(BridgeHTTPError) as error:
            await self.bridge.apply(session_id, code, owner or self.owner, _BOT, self.ctx)
        assert error.value.status == status, "Real bridge returned an unexpected rejection status"
        assert await self.state() == before, "Rejected official proposal changed direct nodes"


@asynccontextmanager
async def _isolated_run():
    _configuration()
    rest = LuckPermsClient(os.environ["OBLP_INTEGRATION_URL"], os.environ["OBLP_INTEGRATION_API_KEY"])
    bridge = EditorBridgeClient(os.environ["OBLP_EDITOR_INTEGRATION_URL"],
                                os.environ["OBLP_EDITOR_INTEGRATION_KEY"], timeout=60)
    run = _Run(rest, bridge, str(uuid4()), str(uuid4()), str(uuid4()),
               "oblpsafe" + uuid4().hex[:20], ContextSet())
    users = []
    groups = []
    try:
        health = await bridge.health()
        assert health["healthy"] is True
        # Track only this run's exact identifiers, including an uncertain write outcome.
        groups.append(run.group)
        await rest.create_group(run.group)
        for owner in (run.owner, run.other_owner):
            users.append(owner)
            await rest.add_nodes("user", owner, [PermissionNode("luckperms.*")])
        users.append(run.target)
        await rest.add_nodes("user", run.target, [PermissionNode(_SENTINEL)])
        yield run
    finally:
        failures = []
        for subject in users:
            try:
                await rest.delete_user(subject)
            except Exception as error:
                failures.append(f"user {subject}: {type(error).__name__} HTTP {getattr(error, 'status', 'n/a')}")
        for group in groups:
            try:
                await rest.delete_group(group)
            except Exception as error:
                failures.append(f"group {group}: {type(error).__name__} HTTP {getattr(error, 'status', 'n/a')}")
        for label, client in (("bridge", bridge), ("REST", rest)):
            try:
                await client.close()
            except Exception as error:
                failures.append(f"{label} close: {type(error).__name__}")
        if failures:
            pytest.fail("Exact random-holder cleanup failed: " + "; ".join(failures), pytrace=False)


def _baseline(session):
    holders = session["snapshot"]["holders"]
    assert len(holders) == 1
    nodes = holders[0]["nodes"]
    # Official editor node context is an object; REST nodes use a different wire shape.
    assert all("context" not in n or isinstance(n["context"], dict) for n in nodes)
    return nodes


def _node(key, value=True, **extra):
    return {"key": key, "value": value, "context": {}, **extra}


async def _upload(run, session, nodes):
    proposal = {"sessionId": session["sessionId"], "changes": [
        {"type": "user", "id": run.target, "nodes": nodes},
    ]}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60), trust_env=False) as wire:
        async with wire.post(
            "https://usercontent.luckperms.net/post",
            data=gzip.compress(json.dumps(proposal).encode("utf-8")),
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            allow_redirects=False,
        ) as response:
            assert response.status in {200, 201}, f"Official proposal upload HTTP {response.status}"
            code = (await response.json())["key"]
            assert isinstance(code, str) and code.isascii() and code.isalnum() and len(code) <= 128
            return code


@pytest.mark.asyncio
async def test_official_safety_owner_and_proposal_code_binding():
    async with _isolated_run() as run:
        first = await run.session()
        second = await run.session(run.other_owner)
        code = await _upload(run, first, _baseline(first) + [_node(_ALLOWED)])
        # An equally privileged different owner cannot take over the original session.
        await run.rejected(first["sessionId"], code, owner=run.other_owner)
        # A valid other-owner session cannot borrow the first session's proposal code.
        await run.rejected(second["sessionId"], code, owner=run.other_owner)


@pytest.mark.asyncio
async def test_official_safety_apply_permission_revoked_after_create():
    async with _isolated_run() as run:
        session = await run.session()
        code = await _upload(run, session, _baseline(session) + [_node(_ALLOWED)])
        await run.rest.add_nodes("user", run.owner, [PermissionNode("luckperms.applyedits", False)])
        assert (await run.rest.check(run.owner, "luckperms.applyedits", QueryOptions())).result == "false"
        await run.rejected(session["sessionId"], code)


@pytest.mark.asyncio
async def test_official_safety_external_snapshot_conflict():
    async with _isolated_run() as run:
        session = await run.session()
        code = await _upload(run, session, _baseline(session) + [_node(_ALLOWED)])
        await run.rest.add_nodes("user", run.target, [PermissionNode("test.editor.safety.external")])
        await run.rejected(session["sessionId"], code, status=409)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["add", "remove"])
async def test_official_safety_reserved_inheritance_change(operation):
    async with _isolated_run() as run:
        if operation == "remove":
            # Seed only our random target's direct node. Never edit/delete the reserved group.
            await run.rest.add_nodes("user", run.target, [PermissionNode(_RESERVED_KEY)])
        session = await run.session()
        before = _baseline(session)
        if operation == "add":
            assert not any(n["key"] == _RESERVED_KEY for n in before)
            # Deliberately misleading type must not bypass official key normalization.
            nodes = before + [_node(_RESERVED_KEY, type="permission")]
        else:
            assert any(n["key"] == _RESERVED_KEY for n in before)
            nodes = [n for n in before if n["key"] != _RESERVED_KEY]
        code = await _upload(run, session, nodes + [_node(_ALLOWED)])
        await run.rejected(session["sessionId"], code)
        # Rejection must occur before the session enters applying/failed (not a replay 409).
        await run.rejected(session["sessionId"], code)


@pytest.mark.asyncio
async def test_official_safety_parent_target_requires_direct_owner_membership():
    async with _isolated_run() as run:
        assert not any(n.key == "group." + run.group for n in await run.rest.get_nodes("user", run.owner))
        session = await run.session()
        code = await _upload(run, session, _baseline(session) + [
            _node(_ALLOWED), _node("group." + run.group),
        ])
        await run.rejected(session["sessionId"], code)
        await run.rejected(session["sessionId"], code)


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["temporary", "false"])
@pytest.mark.parametrize("operation", ["add", "remove"])
async def test_official_safety_changed_unsupported_inheritance_first_stage(variant, operation):
    async with _isolated_run() as run:
        # Permit normal membership checks so these cases isolate the phase-one node guard.
        await run.rest.add_nodes("user", run.owner, [PermissionNode("group." + run.group)])
        key = "group." + run.group
        expiry = 4000000000 if variant == "temporary" else None
        value = variant != "false"
        if operation == "remove":
            await run.rest.add_nodes("user", run.target, [PermissionNode(key, value, expiry=expiry)])
        session = await run.session()
        before = _baseline(session)
        if operation == "add":
            assert not any(n["key"] == key for n in before)
            extra = {"expiry": expiry} if expiry is not None else {}
            nodes = before + [_node(key, value, **extra)]
        else:
            assert any(n["key"] == key and n["value"] == value for n in before)
            nodes = [n for n in before if n["key"] != key]
        code = await _upload(run, session, nodes + [_node(_ALLOWED)])
        await run.rejected(session["sessionId"], code)
        await run.rejected(session["sessionId"], code)


@pytest.mark.asyncio
async def test_official_safety_unknown_session():
    async with _isolated_run() as run:
        # Unknown-session lookup must reject locally without fetching a remote proposal.
        await run.rejected("oblpsafe" + uuid4().hex, "oblpsafe" + uuid4().hex, status=404)
