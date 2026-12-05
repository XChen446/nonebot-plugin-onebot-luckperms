"""Scripted Java wire fixtures over real loopback HTTP, not official E2E.

These tests verify transport and validation. They do not prove an official
editor key, signature or Java application has been exercised successfully.
"""
import asyncio
import json
import socket
import time
from contextlib import asynccontextmanager
from itertools import product

import pytest
from aiohttp import web

from nonebot_plugin_onebot_luckperms.backend.models import ContextSet
from nonebot_plugin_onebot_luckperms.editor import bridge as bridge_module
from nonebot_plugin_onebot_luckperms.editor.bridge import (
    BridgeError, BridgeHTTPError, BridgeProtocolError, EditorBridgeClient,
)

OWNER = "c1d60c50-70b5-4722-8057-87767557e50d"
CONTEXTS = ContextSet((("role", "admin"), ("role", "member")))
SCOPE = {"type": "global"}
HEALTH = {"healthy": True, "version": "1", "luckPermsVersion": "5.5.15", "mode": "manual_apply_code"}
SESSION = {"sessionId": "FixtureKey123", "url": "https://luckperms.net/editor/FixtureKey123",
           "expiresAt": 2000000000, "scope": SCOPE, "snapshot": {"holders": [], "tracks": []}}


@asynccontextmanager
async def endpoint(handler, *, timeout=20):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    site = web.SockSite(runner, sock)
    await site.start()
    client = EditorBridgeClient(f"http://127.0.0.1:{sock.getsockname()[1]}/api/", "test-secret", timeout)
    try:
        yield client
    finally:
        await client.close()
        await runner.cleanup()


@asynccontextmanager
async def scripted(value, *, status=200, raw=False, content_type="application/json", headers=None):
    calls = []

    async def handler(request):
        body = await request.read()
        calls.append({"method": request.method, "path": request.path,
                      "body": json.loads(body) if body else None,
                      "auth": request.headers.get("Authorization"),
                      "cookie": request.headers.get("Cookie")})
        if raw:
            return web.Response(body=value, status=status, content_type=content_type, headers=headers)
        return web.json_response(value, status=status, headers=headers)

    async with endpoint(handler) as client:
        yield client, calls


async def create(client, scope=SCOPE, **kwargs):
    return await client.create_session(OWNER, "bot-123", CONTEXTS, scope, ["lp.editor"], **kwargs)


async def apply(client, **kwargs):
    return await client.apply(kwargs.get("session_id", "FixtureKey123"), kwargs.get("code", "Code123"),
                              kwargs.get("owner", OWNER), "bot-123", CONTEXTS)


@pytest.mark.parametrize("scope", [SCOPE, {"type": "user", "id": OWNER}, {"type": "group", "id": "staff"}])
async def test_create_wire(scope):
    response = {**SESSION, "scope": scope}
    async with scripted(response, status=201) as (client, calls):
        assert await create(client, scope) == response
        assert calls == [{"method": "POST", "path": "/api/v1/editor/sessions", "auth": "Bearer test-secret",
                          "cookie": None, "body": {"owner": OWNER, "botId": "bot-123",
                          "contexts": CONTEXTS.to_pairs(), "scope": scope, "knownPermissions": ["lp.editor"]}}]


@pytest.mark.parametrize("realtime", [True, False])
async def test_create_explicit_realtime_wire(realtime):
    response = dict(SESSION, realtime=realtime)
    async with scripted(response, status=201) as (client, calls):
        assert await create(client, realtime=realtime) == response
        assert calls[0]["body"]["realtime"] is realtime
        assert len(calls) == 1


async def test_create_none_omits_realtime_field():
    async with scripted(SESSION) as (client, calls):
        assert await create(client, realtime=None) == SESSION
        assert "realtime" not in calls[0]["body"]


@pytest.mark.parametrize("realtime", [0, 1, "true", "false", [], {}, 0.0, 1.0])
async def test_create_invalid_realtime_not_sent(realtime):
    async with scripted(SESSION) as (client, calls):
        with pytest.raises(ValueError, match="realtime"):
            await create(client, realtime=realtime)
        assert calls == []


async def test_create_realtime_is_keyword_only():
    async with scripted(SESSION) as (client, calls):
        with pytest.raises(TypeError):
            await client.create_session(OWNER, "bot", CONTEXTS, SCOPE, (), False)
        assert calls == []


@pytest.mark.parametrize("realtime", [True, False])
@pytest.mark.parametrize("returned", [None, True, False, 0, 1, "false"])
async def test_create_explicit_realtime_response_must_match(realtime, returned):
    response = dict(SESSION)
    if returned is not None:
        response["realtime"] = returned
    async with scripted(response) as (client, calls):
        if type(returned) is bool and returned is realtime:
            assert await create(client, realtime=realtime) == response
        else:
            with pytest.raises(BridgeProtocolError):
                await create(client, realtime=realtime)
        assert len(calls) == 1


@pytest.mark.parametrize("status", ["applied", "no_changes", "partial", "unknown"])
async def test_apply_outcomes_are_preserved(status):
    response = {"status": status, "changes": 2, "sessionId": SESSION["sessionId"]}
    async with scripted(response) as (client, calls):
        assert await apply(client) == response
        assert calls[0]["method"] == "POST"
        assert calls[0]["path"] == "/api/v1/editor/apply"
        assert calls[0]["body"] == {"sessionId": SESSION["sessionId"], "code": "Code123",
                                     "owner": OWNER, "botId": "bot-123", "contexts": CONTEXTS.to_pairs()}
        assert len(calls) == 1


async def test_health_wire_and_lifecycle():
    async with scripted(HEALTH) as (client, calls):
        assert await client.health() == HEALTH
        await client.start()
        await client.close()
        await client.close()
        with pytest.raises(BridgeError, match="closed"):
            await client.health()
        assert len(calls) == 1
        await client.start()
        await client.health()
        assert calls[-1]["path"] == "/api/health" and calls[-1]["body"] is None


@pytest.mark.parametrize("url", ["", "https://u:secret@example.com", "file:///tmp", "http://x?",
    "https://x#", "http://x:0", "http://x:65536", "http://x:", "http://x\\a", "http://x/../api",
    "http://x/%2e%2e/api", "http://x/%252e%252e/api", "http://x/%0a", "http://x/%5c",
    "http://x/ a", "http://x\n", "https://%65xample.com", "http://x/%ff"])
def test_base_url_rejected(url):
    with pytest.raises(ValueError):
        EditorBridgeClient(url, "test-secret")


@pytest.mark.parametrize("key", [None, "", "a b", "a\r\nb", "中文", "x\x7f"])
def test_api_key_rejected(key):
    with pytest.raises(ValueError):
        EditorBridgeClient("http://127.0.0.1", key)


@pytest.mark.parametrize("timeout", [True, 0, -1, float("nan"), float("inf"), "20"])
def test_timeout_rejected(timeout):
    with pytest.raises(ValueError):
        EditorBridgeClient("http://127.0.0.1", "test-secret", timeout)


@pytest.mark.parametrize("scope", [{}, {"type": []}, {"type": "all"}, {"type": "global", "id": "x"},
    {"type": "user", "id": "123"}, {"type": "user"}, {"type": "group", "id": "../x"},
    {"type": "group", "id": "x y"}, {"type": "group", "id": "x", "extra": True}])
async def test_scope_validation_before_transport(scope):
    async with scripted(SESSION) as (client, calls):
        with pytest.raises(ValueError):
            await create(client, scope)
        assert calls == []


@pytest.mark.parametrize("kwargs", [{"session_id": ""}, {"session_id": "not/a/key"}, {"code": "a-b"},
    {"code": "https://evil"}, {"code": "x\n"}, {"code": "中文"}, {"code": "a" * 129}, {"owner": "no"}])
async def test_apply_validation_before_transport(kwargs):
    async with scripted({"status": "applied"}) as (client, calls):
        with pytest.raises(ValueError):
            await apply(client, **kwargs)
        assert calls == []


@pytest.mark.parametrize("update", [
    {"sessionId": ""}, {"sessionId": "key-with-dash"}, {"sessionId": OWNER},
    {"url": "https://luckperms.net/editor/OtherKey"}, {"url": "http://luckperms.net/editor/FixtureKey123"},
    {"url": "https://luckperms.net.evil/editor/FixtureKey123"},
    {"url": "https://luckperms.net/editor/FixtureKey123?x=1"},
    {"url": "https://luckperms.net/editor/FixtureKey123#x"},
    {"url": "https://luckperms.net:443/editor/FixtureKey123"},
    {"url": "https://u@luckperms.net/editor/FixtureKey123"},
    {"url": "https://luckperms.net/editor/%46ixtureKey123"},
    {"expiresAt": True}, {"expiresAt": 2000000000.0}, {"expiresAt": "2000000000"},
    {"expiresAt": int(time.time()) - 1}, {"expiresAt": 253402300800},
    {"scope": {"type": "group", "id": "staff"}}, {"snapshot": []},
])
async def test_session_response_rejected(update):
    async with scripted({**SESSION, **update}) as (client, calls):
        with pytest.raises(BridgeProtocolError):
            await create(client)
        assert len(calls) == 1


@pytest.mark.parametrize("field", ["sessionId", "url", "expiresAt", "scope"])
async def test_session_required_fields(field):
    response = dict(SESSION)
    response.pop(field)
    async with scripted(response) as (client, _):
        with pytest.raises(BridgeProtocolError):
            await create(client)


@pytest.mark.parametrize("response", [{}, {"status": True}, {"status": "success"}, {"status": "rejected"},
    {"status": "applied", "changes": True}, {"status": "partial", "changes": -1},
    {"status": "unknown", "changes": {}}, {"status": "applied", "sessionId": "OtherKey"}])
async def test_apply_response_rejected(response):
    async with scripted(response) as (client, _):
        with pytest.raises(BridgeProtocolError):
            await apply(client)


@pytest.mark.parametrize("raw", [b'[]', b'null', b'{', b'{"x":1,"x":2}',
    b'{"nested":{"x":1,"x":2}}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":1e999}',
    b'{"x":"\\ud800"}', b'{"x":"\xff"}', b'\xff\xfe{\x00}\x00'])
async def test_strict_json(raw):
    async with scripted(raw, raw=True) as (client, _):
        with pytest.raises(BridgeProtocolError):
            await client.health()


@pytest.mark.parametrize("update", [{"healthy": 1}, {"healthy": "true"}, {"version": "2"},
    {"version": 1}, {"luckPermsVersion": "5.5.16"}, {"mode": "automatic_socket"}])
async def test_health_incompatible_contract_rejected(update):
    async with scripted({**HEALTH, **update}) as (client, _):
        with pytest.raises(BridgeProtocolError):
            await client.health()


# Exact old/new matrix: absent profile is legacy, never a wildcard for new LP.
HEALTH_MATRIX = [
    (version, mode, lp_version, profile)
    for version, mode, lp_version, profile in product(
        ("1", "2"), ("manual_apply_code", "trust_realtime"),
        ("5.5.15", "5.5.93", "5.5.94"),
        ("absent", "lp-5.5.15", "lp-5.5.93", "lp-5.5.x"),
    )
]
VERIFIED_HEALTH = {
    ("1", "manual_apply_code", "5.5.15", "absent"),
    ("2", "trust_realtime", "5.5.15", "absent"),
    ("1", "manual_apply_code", "5.5.15", "lp-5.5.15"),
    ("2", "trust_realtime", "5.5.15", "lp-5.5.15"),
    ("2", "trust_realtime", "5.5.93", "lp-5.5.93"),
}


@pytest.mark.parametrize("version,mode,lp_version,profile", HEALTH_MATRIX)
async def test_health_exact_old_new_profile_matrix(version, mode, lp_version, profile):
    health = dict(HEALTH, version=version, mode=mode, luckPermsVersion=lp_version)
    if profile != "absent":
        health["profile"] = profile
    async with scripted(health) as (client, calls):
        if (version, mode, lp_version, profile) in VERIFIED_HEALTH:
            assert await client.health() == health
        else:
            with pytest.raises(BridgeProtocolError):
                await client.health()
        assert len(calls) == 1
        assert calls[0]["method"] == "GET" and calls[0]["path"] == "/api/health"
        assert calls[0]["body"] is None


@pytest.mark.parametrize("update", [
    {"profile": None}, {"profile": ""}, {"profile": []}, {"profile": {}},
    {"profile": True}, {"profile": 15}, {"profile": "lp-5.5.15\n"},
    {"luckPermsVersion": None}, {"luckPermsVersion": []}, {"luckPermsVersion": {}},
    {"luckPermsVersion": 5.5}, {"luckPermsVersion": "5.5.x"},
    {"luckPermsVersion": "5.5.93-SNAPSHOT", "profile": "lp-5.5.93"},
])
async def test_health_profile_and_actual_version_are_not_coerced(update):
    health = dict(HEALTH, version="2", mode="trust_realtime", **update)
    async with scripted(health) as (client, _):
        with pytest.raises(BridgeProtocolError):
            await client.health()


@pytest.mark.parametrize("field", list(HEALTH))
async def test_health_required_fields(field):
    response = dict(HEALTH)
    response.pop(field)
    async with scripted(response) as (client, _):
        with pytest.raises(BridgeProtocolError):
            await client.health()


async def test_code_bounds_and_optional_payload_fields():
    session_id = "K" * 128
    response = {"sessionId": session_id, "url": "https://luckperms.net/editor/" + session_id,
                "expiresAt": 2000000000, "scope": SCOPE}
    async with scripted(response) as (client, _):
        assert await client.create_session(OWNER, "bot", ContextSet(), SCOPE) == response
    async with scripted({"status": "no_changes"}) as (client, _):
        assert await apply(client, session_id=session_id, code="C" * 128) == {"status": "no_changes"}
    async with scripted({**SESSION, "sessionId": "K" * 129}) as (client, _):
        with pytest.raises(BridgeProtocolError):
            await create(client)


async def test_wrong_content_type_and_response_limit():
    async with scripted(b'{}', raw=True, content_type="text/plain") as (client, _):
        with pytest.raises(BridgeProtocolError):
            await client.health()
    async with scripted(b' ' * (2 * 1024 * 1024 + 1), raw=True) as (client, _):
        with pytest.raises(BridgeProtocolError, match="size limit"):
            await client.health()


async def test_streaming_response_limit():
    async def handler(request):
        response = web.StreamResponse(headers={"Content-Type": "application/json"})
        await response.prepare(request)
        try:
            for _ in range(34):
                await response.write(b" " * 65536)
            await response.write_eof()
        except (ConnectionResetError, OSError):
            pass
        return response
    async with endpoint(handler) as client:
        with pytest.raises(BridgeProtocolError, match="size limit"):
            await client.health()


@pytest.mark.parametrize("status", [301, 302, 307, 308, 400, 401, 403, 404, 409, 410, 413, 429, 500, 503])
async def test_http_errors_no_redirect_and_redacted(status):
    async with scripted({"error": "test-secret Code123 remote"}, status=status,
                        headers={"Location": "/api/redirected"}) as (client, calls):
        with pytest.raises(BridgeHTTPError) as error:
            await apply(client)
        assert error.value.status == status
        assert "test-secret" not in str(error.value) and "Code123" not in str(error.value)
        assert len(calls) == 1


async def test_cookie_and_environment_ignored(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    async with scripted(HEALTH, headers={"Set-Cookie": "secret=remote; Path=/"}) as (client, calls):
        await client.health()
        await client.health()
        assert all(call["cookie"] is None for call in calls)
        assert all(call["auth"] == "Bearer test-secret" for call in calls)


@pytest.mark.parametrize("phase", ["request", "response-body"])
async def test_timeout_write_not_retried(monkeypatch, phase):
    calls, entered, released = [], [], []
    timeout = asyncio.TimeoutError("private timeout detail")
    class Body:
        async def iter_chunked(self, size):
            raise timeout
            yield b"not reached"
    class Response:
        status = 200
        content_type = "application/json"
        content_length = None
        content = Body()
    class Request:
        async def __aenter__(self):
            entered.append(phase)
            if phase == "request":
                raise timeout
            return Response()
        async def __aexit__(self, *exc):
            released.append(phase)
    def request(method, url, **kwargs):
        # Count dispatch attempts, not a server's ability to accept in 20ms.
        calls.append((method, url, kwargs))
        return Request()
    client = EditorBridgeClient("http://127.0.0.1:1/api/", "test-secret", 0.02)
    await client.start()
    session = client._session
    monkeypatch.setattr(session, "request", request)
    try:
        with pytest.raises(BridgeError, match="outcome may be unknown") as caught:
            await apply(client)
        assert caught.value.__context__ is timeout and caught.value.__suppress_context__
        assert "private timeout detail" not in str(caught.value)
        assert calls == [("POST", "http://127.0.0.1:1/api/v1/editor/apply", {
            "data": json.dumps({"owner": OWNER, "botId": "bot-123",
                "contexts": CONTEXTS.to_pairs(), "sessionId": "FixtureKey123", "code": "Code123"},
                allow_nan=False, ensure_ascii=False).encode("utf-8"),
            "headers": {"Accept": "application/json", "Authorization": "Bearer test-secret",
                "Content-Type": "application/json"}, "allow_redirects": False})]
        assert entered == [phase]
        assert released == ([] if phase == "request" else [phase])
    finally:
        await client.close()
    assert session.closed


async def test_real_http_response_timeout_after_request_received():
    received, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def handler(request):
        calls.append(await request.json())
        received.set()
        await release.wait()
        return web.json_response({"status": "applied"})
    async with endpoint(handler, timeout=5) as client:
        task = asyncio.create_task(apply(client))
        arrival = asyncio.create_task(received.wait())
        try:
            done, _ = await asyncio.wait({task, arrival}, return_when=asyncio.FIRST_COMPLETED)
            assert done == {arrival} and received.is_set() and not task.done(), "Request must arrive before response timeout"
            with pytest.raises(BridgeError, match="outcome may be unknown") as caught:
                await task
            assert isinstance(caught.value.__context__, asyncio.TimeoutError)
            assert caught.value.__suppress_context__ and "test-secret" not in str(caught.value)
            assert len(calls) == 1
            assert calls[0]["sessionId"] == "FixtureKey123" and calls[0]["code"] == "Code123"
        finally:
            release.set()
            for pending in (task, arrival):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, arrival, return_exceptions=True)


async def test_connection_lost_write_not_retried():
    calls = []
    async def handler(request):
        calls.append(await request.json())
        request.transport.close()
        return web.Response()
    async with endpoint(handler) as client:
        with pytest.raises(BridgeError) as error:
            await apply(client)
        assert len(calls) == 1 and "test-secret" not in str(error.value)


async def test_oversized_request_and_invalid_collections_not_sent():
    async with scripted(SESSION) as (client, calls):
        with pytest.raises(ValueError, match="oversized"):
            await client.create_session(OWNER, "bot", CONTEXTS, SCOPE, ["p" * 4096] * 600)
        for permissions in ("permission", {}, [None]):
            with pytest.raises(ValueError):
                await client.create_session(OWNER, "bot", CONTEXTS, SCOPE, permissions)
        with pytest.raises(ValueError):
            await client.create_session(OWNER, "bot", {}, SCOPE)
        assert calls == []


@pytest.mark.parametrize('lp_version,profile', [
    ('5.5.15', None), ('5.5.15', 'lp-5.5.15'), ('5.5.93', 'lp-5.5.93'),
])
async def test_v2_health_and_explicit_realtime(lp_version, profile):
    health = dict(HEALTH, version='2', mode='trust_realtime', luckPermsVersion=lp_version)
    if profile is not None:
        health['profile'] = profile
    async def handler(request):
        if request.path.endswith('/health'):
            return web.json_response(health)
        return web.json_response({**SESSION, 'realtime': True})
    async with endpoint(handler) as client:
        assert (await client.health())['version'] == '2'
        assert (await create(client))['realtime'] is True


@pytest.mark.parametrize('version,mode', [('1', 'trust_realtime'), ('2', 'manual_apply_code'),
                                        (2, 'trust_realtime'), (True, 'trust_realtime')])
async def test_health_exact_tuple(version, mode):
    async with scripted({**HEALTH, 'version': version, 'mode': mode}) as (client, _):
        with pytest.raises(BridgeProtocolError):
            await client.health()


@pytest.mark.parametrize('version,mode,lp_version,profile', sorted(VERIFIED_HEALTH))
async def test_verified_profiles_preserve_realtime_contract(version, mode, lp_version, profile):
    health = dict(HEALTH, version=version, mode=mode, luckPermsVersion=lp_version)
    if profile != 'absent':
        health['profile'] = profile
    response = SESSION if version == '2' else dict(SESSION, realtime=True)
    async def handler(request):
        return web.json_response(health if request.path.endswith('/health') else response)
    async with endpoint(handler) as client:
        await client.health()
        with pytest.raises(BridgeProtocolError):
            await create(client)


@pytest.mark.parametrize('version,mode,lp_version,profile', sorted(VERIFIED_HEALTH))
@pytest.mark.parametrize('realtime', [True, False])
async def test_verified_profiles_explicit_realtime(version, mode, lp_version, profile, realtime):
    health = dict(HEALTH, version=version, mode=mode, luckPermsVersion=lp_version)
    if profile != 'absent':
        health['profile'] = profile
    response = dict(SESSION, realtime=realtime)
    calls = []
    async def handler(request):
        if request.path.endswith('/health'):
            return web.json_response(health)
        calls.append(await request.json())
        return web.json_response(response)
    async with endpoint(handler) as client:
        await client.health()
        if version == '1' and realtime:
            with pytest.raises(BridgeProtocolError):
                await create(client, realtime=realtime)
        else:
            assert await create(client, realtime=realtime) == response
        assert len(calls) == 1 and calls[0]['realtime'] is realtime


@pytest.mark.parametrize('status', ['trusted', 'rejected'])
async def test_trust_wire(status):
    response = {'sessionId': 'FixtureKey123', 'status': status}
    async with scripted(response) as (client, calls):
        assert await client.trust('FixtureKey123', 'abcd-0123', OWNER, 'bot-123', CONTEXTS) == response
        assert calls[0]['path'].endswith('/v1/editor/trust')
        assert calls[0]['body'] == {'sessionId': 'FixtureKey123', 'nonce': 'abcd-0123',
                                   'owner': OWNER, 'botId': 'bot-123', 'contexts': CONTEXTS.to_pairs()}


@pytest.mark.parametrize('nonce', ['', 'a-b', 'a\n', '汉字', 'A' * 129, None, 'Nonce123', 'ABCD-0123', 'abcd-012g', 'abcd0123', 'abcd-0123\n'])
async def test_invalid_trust_nonce_not_sent(nonce):
    async with scripted({}) as (client, calls):
        with pytest.raises(ValueError):
            await client.trust('FixtureKey123', nonce, OWNER, 'bot-123', CONTEXTS)
        assert not calls


def event_response(events=(), current='FixtureKey123'):
    return {'sessionId': 'FixtureKey123', 'currentSessionId': current,
            'expiresAt': int(time.time()) + 300, 'events': list(events)}


async def test_events_wire_browser_is_only_safe_display():
    response = event_response([{'type': 'trust_required', 'nonce': 'abcd-0123',
                               'browser': '\nChrome\u202e\x00' + 'x' * 200}])
    async with scripted(response) as (client, calls):
        data = await client.events('FixtureKey123', OWNER, 'bot-123', CONTEXTS)
        assert len(data['events'][0]['browser']) == 160
        assert data['events'][0]['browser'].startswith('Chrome')
        assert '\u202e' not in data['events'][0]['browser']
        assert calls[0]['path'].endswith('/v1/editor/events')
        assert 'nonce' not in calls[0]['body']


@pytest.mark.parametrize('events', [[{'type': 'evil', 'payload': 'SECRET'}],
    [{'type': 'trust_required'}], [{'type': 'trust_required', 'nonce': 'bad/key'}],
    [{'type': 'trust_required', 'nonce': 'Nonce123'}], [{'type': 'trust_required', 'nonce': 'ABCD-0123'}],
    [{'type': 'trust_required', 'nonce': 'abcd-012g'}], [{'type': 'trust_required', 'nonce': 'abcd-0123\n'}],
    [{'type': 'connected', 'nonce': 'abcd-0123'}], [{'type': 'partial', 'newSessionId': 'Next'}],
    [{'type': 'applied', 'changes': True}], [{'type': 'connected', 'browser': {}}],
    [{'type': 'connected'}] * 257])
async def test_events_reject_unsafe_schema(events):
    async with scripted(event_response(events)) as (client, _):
        with pytest.raises(BridgeProtocolError) as error:
            await client.events('FixtureKey123', OWNER, 'bot-123', CONTEXTS)
        assert 'SECRET' not in str(error.value)


async def test_events_followup_exact_id_and_expiry():
    response = event_response(current='Next')
    response['events'] = [{'type': 'applied', 'newSessionId': 'Next', 'expiresAt': response['expiresAt']}]
    async with scripted(response) as (client, _):
        assert (await client.events('FixtureKey123', OWNER, 'bot-123', CONTEXTS))['currentSessionId'] == 'Next'
    for update in [{'currentSessionId': 'Foreign'}, {'expiresAt': True},
                   {'expiresAt': int(time.time()) + 1000}, {'events': []}]:
        async with scripted({**response, **update}) as (client, _):
            with pytest.raises(BridgeProtocolError):
                await client.events('FixtureKey123', OWNER, 'bot-123', CONTEXTS)


@pytest.mark.parametrize('kind', ['trust_required', 'connected', 'applied', 'rejected',
                                 'partial', 'unknown', 'closed', 'followup_failed'])
async def test_all_event_types_allow_current_typed_expiry(kind):
    response = event_response()
    event = {'type': kind, 'expiresAt': response['expiresAt']}
    if kind == 'trust_required':
        event['nonce'] = 'abcd-0123'
    response['events'] = [event]
    async with scripted(response) as (client, _):
        data = await client.events('FixtureKey123', OWNER, 'bot-123', CONTEXTS)
        assert data['events'] == [event]


@pytest.mark.parametrize('expiry', [True, 'future', int(time.time()) - 1,
                                    int(time.time()) + 1000, int(time.time()) + 400])
@pytest.mark.parametrize('kind', ['trust_required', 'connected'])
async def test_nonfollowup_event_expiry_must_be_valid_and_match_top(kind, expiry):
    response = event_response()
    event = {'type': kind, 'expiresAt': expiry}
    if kind == 'trust_required':
        event['nonce'] = 'abcd-0123'
    response['events'] = [event]
    async with scripted(response) as (client, _):
        with pytest.raises(BridgeProtocolError):
            await client.events('FixtureKey123', OWNER, 'bot-123', CONTEXTS)


@pytest.mark.parametrize('code,status,route,phase,category', [
    ('unauthorized',401,'apply','initialize','backend_auth'),
    ('permission_denied',403,'apply','apply','authorization'),
    ('argument_permission_denied',403,'open','open','authorization'),
    ('scope_expansion',403,'apply','apply','authorization'),
    ('invalid_nonce',403,'trust','trust','authorization'),
    ('unknown_session',404,'events','events','http'),
    ('snapshot_conflict',409,'trust','trust','http'),
    ('trust_readback_failed',503,'trust','verify','unavailable'),
])
async def test_controlled_error_projection(code, status, route, phase, category):
    attempted = phase == 'verify'
    payload = {'status':'rejected', 'outcome': 'unknown' if attempted else 'not_started' if route == 'events' else 'rejected',
               'writeAttempted':attempted, 'error':{'code':code,'phase':phase,'message':'Bearer TOPSECRET Code123'}}
    async with scripted(payload, status=status) as (client, calls):
        with pytest.raises(BridgeHTTPError) as caught:
            if route == 'apply':
                await apply(client)
            elif route == 'open':
                await create(client)
            elif route == 'trust':
                await client.trust('FixtureKey123','abcd-0123',OWNER,'bot-123',CONTEXTS)
            else:
                await client.events('FixtureKey123',OWNER,'bot-123',CONTEXTS)
        error = caught.value
        assert (error.fault.category,error.fault.phase,error.code,error.status) == (category,phase,code,status)
        assert error.result.write_attempted is attempted
        assert 'TOPSECRET' not in repr(vars(error)) and 'Code123' not in str(error)
        assert len(calls) == 1


@pytest.mark.parametrize('payload,category', [
    ({'status':'rejected','error':{'code':'new_remote_code'}},'http'),
    ({'status':'rejected','error':{'code':'Bearer TOPSECRET'}},'protocol'),
    ({'status':'rejected','error':{'code':[]}},'protocol'),
    ({'status':'rejected','error':{'code':'unauthorized'}},'protocol'),
    ({'status':'rejected','error':{'code':'permission_denied','extra':'TOPSECRET'}},'protocol'),
    ({'status':'rejected','outcome':'rejected','error':{'code':'permission_denied'}},'protocol'),
    ({'status':'rejected','outcome':'rejected','writeAttempted':False,'error':{'code':'permission_denied','phase':'verify'}},'protocol'),
    ({'status':'rejected','outcome':'completed','writeAttempted':True,'error':{'code':'permission_denied','phase':'apply'}},'protocol'),
    ({'status':'rejected','outcome':'rejected','writeAttempted':False,'error':{'code':'permission_denied','phase':'apply'},'extra':'TOPSECRET'},'protocol'),
    ({'error':'TOPSECRET'},'protocol'),
])
async def test_malicious_error_cannot_prove_rejection(payload, category):
    async with scripted(payload,status=403) as (client,calls):
        with pytest.raises(BridgeHTTPError) as caught:
            await apply(client)
        assert caught.value.status == 403 and caught.value.code is None
        assert caught.value.fault.category == category
        assert caught.value.result.outcome == 'unknown' and caught.value.result.write_attempted
        assert 'TOPSECRET' not in repr(vars(caught.value)) and len(calls) == 1


@pytest.mark.parametrize('code,status,expected', [('snapshot_conflict',409,'unknown'),('holder_missing',503,'unknown'),
    ('trust_rejected',403,'unknown'),('trust_side_effect_conflict',409,'unknown'),('trust_readback_failed',503,'unknown'),
    ('permission_denied',403,'rejected'),('socket_unavailable',409,'rejected'),('argument_permission_denied',403,'unknown')])
async def test_old_trust_rejection_is_conservative(code,status,expected):
    async with scripted({'status':'rejected','error':{'code':code}},status=status) as (client,calls):
        with pytest.raises(BridgeHTTPError) as caught:
            await client.trust('FixtureKey123','abcd-0123',OWNER,'bot-123',CONTEXTS)
        assert caught.value.result.outcome == expected and len(calls) == 1


@pytest.mark.parametrize('update',[{'outcome':'completed'},{'writeAttempted':False},{'fault':None},
    {'fault':{'code':'permission_denied','phase':'apply'}},{'fault':{'code':'snapshot_conflict','phase':'apply'}},
    {'secondary':[{'code':'unauthorized','phase':'close'}]},{'retryable':True},{'newSessionId':'Next'},
    {'unexpected':'TOPSECRET'}])
async def test_new_success_contradictions_are_protocol(update):
    response = dict({'sessionId':'FixtureKey123','status':'partial','outcome':'partial','writeAttempted':True,
                     'fault':{'code':'backend_unavailable','phase':'verify'}},**update)
    async with scripted(response) as (client,calls):
        with pytest.raises(BridgeProtocolError) as caught:
            await apply(client)
        assert caught.value.result.outcome == 'unknown' and caught.value.fault.phase == 'apply'
        assert len(calls) == 1


@pytest.mark.parametrize('event',[{'type':'closed','fault':{'code':'backend_unavailable','phase':'verify'}},
    {'type':'unknown','fault':{'code':'unauthorized','phase':'apply'}},
    {'type':'connected','secondary':[]},{'type':'followup_failed','secondary':[{'code':'internal_failure','phase':'cleanup'}]}])
async def test_events_invalid_fault_batch_rejected(event):
    async with scripted(event_response([{'type':'applied'},event])) as (client,calls):
        with pytest.raises(BridgeProtocolError) as caught:
            await client.events('FixtureKey123',OWNER,'bot-123',CONTEXTS)
        assert caught.value.result.outcome == 'not_started' and caught.value.fault.phase == 'events'


async def test_cancel_error_body_is_not_converted(monkeypatch):
    class Content:
        async def iter_chunked(self,size):
            raise asyncio.CancelledError
            yield b''
    class Response:
        status = 403
        content_type = 'application/json'
        content_length = None
        content = Content()
    class Request:
        async def __aenter__(self): return Response()
        async def __aexit__(self,*args): pass
    client = EditorBridgeClient('http://127.0.0.1:1','test-secret')
    await client.start()
    monkeypatch.setattr(client._session,'request',lambda *a,**kw: Request())
    try:
        with pytest.raises(asyncio.CancelledError): await apply(client)
    finally:
        await client.close()


@pytest.mark.parametrize('status,outcome,binding', [
    ('applied', 'completed', binding)
    for binding in ['missing', None, True, 42, [], {}, '', 'foreignId', 'FixtureKey123\n', 'K' * 129]
] + [
    ('no_changes', 'completed', 'missing'),
    ('partial', 'partial', 'missing'),
    ('unknown', 'unknown', 'missing'),
])
async def test_new_apply_requires_exact_request_session_binding(status, outcome, binding):
    response = {'status': status, 'outcome': outcome, 'writeAttempted': True}
    if status in {'partial', 'unknown'}:
        response['fault'] = {'code': 'backend_unavailable', 'phase': 'verify'}
    if binding != 'missing':
        response['sessionId'] = binding
    async with scripted(response) as (client, calls):
        with pytest.raises(BridgeProtocolError) as caught:
            await apply(client)
        fault, result = caught.value.fault, caught.value.result
        assert (fault.category, fault.phase, fault.source) == ('protocol', 'apply', 'bridge')
        assert result.outcome == 'unknown' and result.write_attempted is True
        assert result.completed_steps == () and result.fault is fault
        assert fault.code is None and 'test-secret' not in repr(vars(caught.value))
        assert len(calls) == 1 and calls[0]['body']['sessionId'] == 'FixtureKey123'


@pytest.mark.parametrize('status,outcome', [('applied', 'completed'), ('no_changes', 'completed'),
                                          ('partial', 'partial'), ('unknown', 'unknown')])
async def test_new_apply_bound_response_projects_same_validated_outcome(status, outcome):
    from nonebot_plugin_onebot_luckperms.editor.bridge import bridge_operation_result
    response = {'sessionId': 'FixtureKey123', 'status': status,
                'outcome': outcome, 'writeAttempted': True}
    if status in {'partial', 'unknown'}:
        response['fault'] = {'code': 'backend_unavailable', 'phase': 'verify'}
        response['secondary'] = [{'code': 'internal_failure', 'phase': 'cleanup'}]
        response['retryable'] = False
    async with scripted(response) as (client, calls):
        data = await apply(client)
        assert data == response
        result = bridge_operation_result(data, 'apply')
        assert result.outcome == outcome and result.write_attempted is True
        assert result.completed_steps == (('apply',) if outcome == 'completed' else ())
        if status in {'partial', 'unknown'}:
            assert result.fault.category == 'unavailable' and result.fault.status is None
            assert result.secondary[0].phase == 'cleanup'
        assert len(calls) == 1

# --- Rate limit: header, typed fault, local cooldown gate (unique cases only) ---

class _Clock:
    """Exact cooldown clock: the test owns every second, no wall waiting."""

    def __init__(self, value=1000.0):
        self.value = float(value)

    def __call__(self):
        return self.value


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(bridge_module, "_monotonic", clock)
    return clock


def test_retry_after_parses_both_legal_forms_and_invents_nothing():
    from datetime import datetime, timezone
    from email.utils import format_datetime
    now, parsed = 1700000000.0, bridge_module._retry_after
    assert parsed("172800", now=now) == 172800.0 and parsed(" 60 ", now=now) == 60.0
    assert parsed("9" * 128, now=now) == float("9" * 128)
    header = format_datetime(datetime.fromtimestamp(now + 90, timezone.utc), usegmt=True)
    assert parsed(header, now=now) == 90
    past = format_datetime(datetime.fromtimestamp(now - 90, timezone.utc), usegmt=True)
    assert parsed(past, now=now) == 0.0
    for unusable in (None, "", "-1", "1.5", "soon", "9" * 129, "Fri, 31 Dec 9999 23:59:59 GMT\n",
                     "Wed, 21 Oct 2015 07:28:00", 30, b"30"):
        assert parsed(unusable, now=now) is None


async def test_typed_rate_limit_parks_cooldown_then_blocks_the_next_write(clock):
    payload = {"status": "rejected", "outcome": "rejected", "writeAttempted": False,
               "error": {"code": "rate_limited", "phase": "apply", "retryAfterSeconds": 45}}
    calls = []

    async def handler(request):
        calls.append(request.path)
        if request.path.endswith("/health"):
            return web.json_response(HEALTH)
        return web.json_response(payload, status=429)

    async with endpoint(handler) as client:
        with pytest.raises(BridgeHTTPError) as caught:
            await apply(client)
        assert (caught.value.result.outcome, caught.value.result.write_attempted) == ("rejected", False)
        assert caught.value.fault.retry_after == 45.0
        clock.value += 10
        with pytest.raises(BridgeHTTPError) as parked:
            await apply(client)
        # Zero HTTP for the parked write: no new call reached the server.
        assert len(calls) == 1 and parked.value.fault.retry_after == 35.0
        assert (parked.value.result.outcome, parked.value.result.write_attempted) == ("rejected", False)
        # A real health request still succeeds on THIS cooled-down client.
        assert await client.health() == HEALTH and calls[-1].endswith("/health") and len(calls) == 2
        assert client._cooldown_remaining() > 0
        assert "test-secret" not in str(parked.value) and "Code123" not in str(parked.value)


async def test_header_and_typed_delay_use_the_longer_cooldown(clock):
    payload = {"status": "rejected", "outcome": "rejected", "writeAttempted": False,
               "error": {"code": "rate_limited", "phase": "apply", "retryAfterSeconds": 5}}
    async with scripted(payload, status=429, headers={"Retry-After": "90"}) as (client, calls):
        with pytest.raises(BridgeHTTPError) as caught:
            await apply(client)
        assert caught.value.fault.retry_after == 90 and client._cooldown_remaining() == pytest.approx(90)
        with pytest.raises(BridgeHTTPError):
            await apply(client)
        assert len(calls) == 1 and caught.value.result.outcome == "rejected"


async def test_cooldown_expiry_allows_the_next_write(clock):
    payload = {"status": "rejected", "outcome": "rejected", "writeAttempted": False,
               "error": {"code": "rate_limited", "phase": "apply", "retryAfterSeconds": 20}}
    responses = [(payload, 429), ({"status": "applied", "sessionId": "FixtureKey123"}, 200)]
    calls = []

    async def handler(request):
        calls.append(request.path)
        body, status = responses[len(calls) - 1]
        return web.json_response(body, status=status)

    async with endpoint(handler) as client:
        with pytest.raises(BridgeHTTPError):
            await apply(client)
        clock.value += 19
        with pytest.raises(BridgeHTTPError):
            await apply(client)
        assert len(calls) == 1
        clock.value += 2
        assert await apply(client) == {"status": "applied", "sessionId": "FixtureKey123"}
        assert len(calls) == 2


async def test_restart_close_and_other_instances_do_not_clear_or_share(clock):
    payload = {"status": "rejected", "outcome": "rejected", "writeAttempted": False,
               "error": {"code": "rate_limited", "phase": "apply", "retryAfterSeconds": 30}}
    async with scripted(payload, status=429) as (client, calls):
        with pytest.raises(BridgeHTTPError):
            await apply(client)
        await client.start()
        await client.close()
        await client.start()
        with pytest.raises(BridgeHTTPError):
            await apply(client)
        assert len(calls) == 1 and client._cooldown_remaining() == pytest.approx(30.0)
        async with scripted({"status": "applied"}) as (other, other_calls):
            assert await apply(other) == {"status": "applied"}
            assert len(other_calls) == 1 and other._cooldown_remaining() == 0.0


async def test_unproven_429_keeps_outcome_but_still_parks_a_cooldown(clock):
    for body in ({"error": {"code": "rate_limited"}},
                 {"status": "applied", "sessionId": "FixtureKey123"},
                 b'not-json'):
        clock.value += 1000
        raw = not isinstance(body, dict)
        async with scripted(body, status=429, raw=raw, headers={"Retry-After": "17"}) as (client, calls):
            with pytest.raises(BridgeHTTPError) as caught:
                await apply(client)
            # A sent POST plus 429 is never a refusal, whatever the body says.
            assert caught.value.result.outcome == "unknown" and caught.value.result.write_attempted
            assert client._cooldown_remaining() == pytest.approx(17.0) and len(calls) == 1


async def test_503_cooldown_requires_an_explicit_service_unavailable(clock):
    async with scripted({"status": "rejected", "error": {"code": "backend_unavailable"}}, status=503,
                        headers={"Retry-After": "9"}) as (client, _):
        with pytest.raises(BridgeHTTPError):
            await apply(client)
        assert client._cooldown_remaining() == pytest.approx(9.0)
    async with scripted({"status": "rejected", "error": {"code": "session_limit"}}, status=503,
                        headers={"Retry-After": "9"}) as (client, _):
        with pytest.raises(BridgeHTTPError):
            await apply(client)
        # A plain 503 keeps its own meaning and never becomes a cooldown.
        assert client._cooldown_remaining() == 0.0


@pytest.mark.parametrize("bound", [
    {"sessionId": "OtherKey"}, {"extra": "TOPSECRET"},
    {"outcome": "completed"}, {"writeAttempted": True},
])
async def test_typed_rate_limit_still_enforces_original_bindings(clock, bound):
    payload = {"status": "rejected", "outcome": "rejected", "writeAttempted": False,
               "error": {"code": "rate_limited", "phase": "apply", "retryAfterSeconds": 30}, **bound}
    async with scripted(payload, status=429) as (client, calls):
        with pytest.raises(BridgeHTTPError) as caught:
            await apply(client)
        assert caught.value.result.outcome == "unknown" and caught.value.result.write_attempted
        assert "TOPSECRET" not in repr(vars(caught.value)) and len(calls) == 1


@pytest.mark.parametrize("retry", [True, "30", 30.0, -1])
async def test_retry_after_seconds_must_be_a_strict_integer(clock, retry):
    payload = {"status": "rejected", "outcome": "rejected", "writeAttempted": False,
               "error": {"code": "rate_limited", "phase": "apply", "retryAfterSeconds": retry}}
    async with scripted(payload, status=429) as (client, calls):
        with pytest.raises(BridgeHTTPError) as caught:
            await apply(client)
        # Unusable duration: no typed wait, but the unproven write stands.
        assert caught.value.result.outcome == "unknown" and caught.value.fault.retry_after is None
        assert client._cooldown_remaining() == 0.0 and len(calls) == 1


async def test_rate_limited_applies_only_to_documented_routes(clock):
    for route, phase in (("apply", "apply"), ("trust", "trust"), ("events", "events")):
        clock.value += 1000
        write = route != "events"
        payload = {"status": "rejected", "error": {"code": "rate_limited", "phase": phase},
                   "outcome": "rejected" if write else "not_started", "writeAttempted": False}
        async with scripted(payload, status=429) as (client, calls):
            with pytest.raises(BridgeHTTPError) as caught:
                await (apply(client) if route == "apply"
                       else client.trust("FixtureKey123", "abcd-0123", OWNER, "bot-123", CONTEXTS)
                       if route == "trust" else client.events("FixtureKey123", OWNER, "bot-123", CONTEXTS))
            assert caught.value.fault.code == "rate_limited" and caught.value.fault.phase == phase
            assert len(calls) == 1
    # A health 429 is still outside the contract.
    clock.value += 1000
    async with scripted({"error": {"code": "rate_limited", "phase": "health"}}, status=429) as (client, _):
        with pytest.raises(BridgeHTTPError) as caught:
            await client.health()
        assert client._cooldown_remaining() == 0.0


async def test_rate_limited_is_legal_in_event_and_followup_secondaries(clock):
    response = event_response([{"type": "partial",
                                "fault": {"code": "rate_limited", "phase": "verify",
                                          "retryAfterSeconds": 12}},
                               {"type": "followup_failed",
                                "secondary": [{"code": "rate_limited", "phase": "followup",
                                               "retryAfterSeconds": 3}]}])
    async with scripted(response) as (client, calls):
        data = await client.events("FixtureKey123", OWNER, "bot-123", CONTEXTS)
        assert data["events"][0]["fault"]["retryAfterSeconds"] == 12
        assert data["events"][1]["secondary"][0]["code"] == "rate_limited"
        assert len(calls) == 1
