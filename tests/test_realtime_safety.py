"""Realtime safety regressions, with explicit evidence boundaries.

Local scripted HTTP only tests Python's typed event/transport boundary; it is
NOT a signature, permission or storage server. Real LP crypto/node checks live
in Java RealtimeSafetyTests (run its main explicitly, not just Maven/Surefire).
The single official test defaults to skip, requires env authorization, permits
only isolated loopback 18080/18081, creates one session and cleans random users.
No socket frames, browser signatures or public proposal POSTs are fabricated.
"""
from copy import deepcopy
import os
import time
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from tests.official.harness import configuration, EntityLedger

from nonebot_plugin_onebot_luckperms.backend import (
    ContextSet, LuckPermsClient, PermissionNode, QueryOptions,
)
from nonebot_plugin_onebot_luckperms.editor.bridge import (
    BridgeHTTPError, BridgeProtocolError, EditorBridgeClient, validate_events,
)
from tests.test_editor_bridge import OWNER, CONTEXTS, scripted


SESSION = "SafetyGeneration1"
NEXT = "SafetyGeneration2"


def events_reply(events=(), **updates):
    return {"sessionId": SESSION, "currentSessionId": SESSION,
            "expiresAt": int(time.time()) + 300, "events": list(events), **updates}


@pytest.mark.parametrize("mutation", [
    {"sessionId": "OtherOwnerSession"}, {"sessionId": None},
    {"currentSessionId": NEXT}, {"currentSessionId": "bad/key"},
    {"events": {}}, {"events": [None]}, {"events": [{"type": []}]},
    {"events": [{"type": "connected", "command": "/op SECRET"}]},
    {"events": [{"type": "connected", "clickEvent": {"action": "run_command"}}]},
    {"events": [{"type": "trust_required", "nonce": "abcd-0123", "publicKey": "SECRET"}]},
    {"events": [{"type": "applied", "changes": -1}]},
    {"events": [{"type": "applied", "changes": 2147483648}]},
    {"events": [{"type": "applied", "changes": 1.0}]},
    {"events": [{"type": "connected", "browser": "x" * 4097}]},
    {"events": [{"type": "connected", "browser": "\ud800"}]},
    {"expiresAt": None}, {"expiresAt": True}, {"expiresAt": 1},
])
async def test_malformed_events_rejected_without_retry_or_remote_detail(mutation):
    response = events_reply()
    response.update(deepcopy(mutation))
    async with scripted(response) as (client, calls):
        with pytest.raises(BridgeProtocolError) as error:
            await client.events(SESSION, OWNER, "bot900", CONTEXTS)
        assert len(calls) == 1
        assert "SECRET" not in str(error.value)
        assert calls[0]["body"] == {"sessionId": SESSION, "owner": OWNER,
                                    "botId": "bot900", "contexts": CONTEXTS.to_pairs()}


@pytest.mark.parametrize("kind", ["partial", "unknown", "rejected", "closed", "followup_failed", "connected"])
def test_nonapplied_event_cannot_promote_generation(kind):
    response = events_reply(currentSessionId=NEXT)
    response["events"] = [{"type": kind, "newSessionId": NEXT,
                           "expiresAt": response["expiresAt"]}]
    with pytest.raises(BridgeProtocolError):
        validate_events(response, SESSION)


@pytest.mark.parametrize("defect", ["missing_expiry", "mismatched_expiry", "wrong_next", "empty", "old_session"])
def test_followup_requires_exact_correlation(defect):
    response = events_reply(currentSessionId=NEXT)
    response["events"] = [{"type": "applied", "newSessionId": NEXT,
                           "expiresAt": response["expiresAt"]}]
    if defect == "missing_expiry":
        response["events"][0].pop("expiresAt")
    elif defect == "mismatched_expiry":
        response["events"][0]["expiresAt"] += 1
    elif defect == "wrong_next":
        response["events"][0]["newSessionId"] = "ForeignGeneration"
    elif defect == "empty":
        response["events"] = []
    else:
        response["sessionId"] = "OldGeneration"
    with pytest.raises(BridgeProtocolError):
        validate_events(response, SESSION)


def test_valid_followup_is_typed_copy_not_remote_object():
    response = events_reply(currentSessionId=NEXT)
    response["events"] = [
        {"type": "trust_required", "nonce": "abcd-0123", "browser": "[Chrome]\n\u202e\u2028"},
        {"type": "applied", "newSessionId": NEXT, "changes": 1, "expiresAt": response["expiresAt"]},
    ]
    original = deepcopy(response)
    checked = validate_events(response, SESSION)
    assert checked["events"][0]["browser"] == "Chrome"
    assert response == original
    checked["events"][1]["changes"] = 999
    assert response["events"][1]["changes"] == 1


@pytest.mark.parametrize("operation", ["trust", "events"])
@pytest.mark.parametrize("status", [403, 409, 410, 429, 503])
async def test_typed_rejection_is_one_post_not_automatic_retry(operation, status):
    async with scripted({"error": "SECRET nonce code"}, status=status) as (client, calls):
        with pytest.raises(BridgeHTTPError) as error:
            if operation == "trust":
                await client.trust(SESSION, "abcd-0123", OWNER, "bot900", CONTEXTS)
            else:
                await client.events(SESSION, OWNER, "bot900", CONTEXTS)
        assert error.value.status == status
        assert "SECRET" not in str(error.value)
        assert len(calls) == 1 and calls[0]["method"] == "POST"


def _real_configuration():
    return configuration("OBLP_REALTIME_SAFETY_ALLOW_WRITES", editor=True)


async def test_real_single_session_typed_binding_and_withdrawal_zero_side_effects():
    """Real typed endpoint denials, not signed realtime/lock-contention E2E.

    One legitimate create means at most one official request/session upload.
    Unknown proposal codes are never fetched: identity or fresh permission must
    reject before fetch. No HELLO/CHANGE_REQUEST frames are sent. Session TTL
    and old-generation rejection are covered only by Java private state fixtures.
    """
    _real_configuration()
    rest = LuckPermsClient(os.environ["OBLP_INTEGRATION_URL"], os.environ["OBLP_INTEGRATION_API_KEY"])
    bridge = EditorBridgeClient(os.environ["OBLP_EDITOR_INTEGRATION_URL"],
                                os.environ["OBLP_EDITOR_INTEGRATION_KEY"], timeout=60)
    owner, target = str(uuid4()), str(uuid4())
    ctx, bot = ContextSet(), "safety900"
    ledger = EntityLedger()
    try:
        assert (await bridge.health())["mode"] == "trust_realtime"
        ledger.track_user(owner)
        await rest.add_nodes("user", owner, [PermissionNode("luckperms.*")])
        ledger.track_user(target)
        await rest.add_nodes("user", target, [PermissionNode("test.realtime.safety.sentinel")])
        session = await bridge.create_session(owner, bot, ctx, {"type": "user", "id": target}, realtime=True)
        assert session["realtime"] is True
        sid = session["sessionId"]

        async def state():
            return {subject: frozenset(await rest.get_nodes("user", subject)) for subject in (owner, target)}

        async def rejected(operation, status):
            before = await state()
            with pytest.raises(BridgeHTTPError) as error:
                await operation()
            assert error.value.status == status, "Unexpected real typed rejection HTTP status"
            assert await state() == before, "Typed rejection mutated full direct-node state"

        # With no browser HELLO, a well-formed nonce has no current attempted key.
        await rejected(lambda: bridge.trust(sid, "abcd-0123", owner, bot, ctx), 403)
        await rejected(lambda: bridge.trust(sid, "abcd-0123", owner, "otherbot", ctx), 403)
        await rejected(lambda: bridge.events(sid, owner, "otherbot", ctx), 403)
        await rejected(lambda: bridge.apply(sid, "NotFetched1", owner, "otherbot", ctx), 403)
        await rejected(lambda: bridge.events("Unknown" + uuid4().hex, owner, bot, ctx), 404)
        # Denials must come from the real official calculator, not a fake server.
        for permission, operation in (
            ("luckperms.trusteditor", lambda: bridge.trust(sid, "abcd-0123", owner, bot, ctx)),
            ("luckperms.editor", lambda: bridge.events(sid, owner, bot, ctx)),
            ("luckperms.applyedits", lambda: bridge.apply(sid, "NotFetched1", owner, bot, ctx)),
        ):
            await rest.add_nodes("user", owner, [PermissionNode(permission, False)])
            assert (await rest.check(owner, permission, QueryOptions())).result == "false"
            await rejected(operation, 403)
    finally:
        await ledger.cleanup(rest, closers=[("bridge", bridge.close), ("REST", rest.close)])
