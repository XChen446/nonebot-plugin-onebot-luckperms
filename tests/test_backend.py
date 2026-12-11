"""Real loopback HTTP transport tests, not a permission-engine simulation.

Each endpoint returns scripted official wire fixtures; no server-side permission
semantics are implemented. Actual Standalone integration is a separate suite.
"""
import asyncio
import socket
from contextlib import asynccontextmanager

import pytest
from aiohttp import web

from nonebot_plugin_onebot_luckperms.backend import (
    ActionQuery, BackendError, BackendHTTPError, BackendProtocolError, ContextSet,
    DEFAULT_QUERY_FLAGS, LuckPermsClient, PermissionDecision, PermissionNode,
    QueryOptions, SearchQuery, get_backend, set_backend,
)

UUID = "c1d60c50-70b5-4722-8057-87767557e50d"
NODE = {"key": "example.use", "type": "permission", "value": False,
        "context": [{"key": "group_id", "value": "123"}], "expiry": 2000000000}
USER = {"uniqueId": UUID, "username": "Luck", "nodes": [NODE], "metadata": {"meta": {}}}
GROUP = {"name": "admin", "nodes": [NODE], "metadata": {"meta": {}}}
TRACK = {"name": "staff", "groups": ["default", "admin"]}


@asynccontextmanager
async def endpoint(handler):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    site = web.SockSite(runner, sock)
    await site.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


@asynccontextmanager
async def scripted(value, status=200, *, text=False):
    calls = []

    async def handler(request):
        raw = await request.read()
        calls.append({"method": request.method, "path": request.path,
                      "query": dict(request.query), "body": raw,
                      "json": await request.json() if raw else None,
                      "authorization": request.headers.get("Authorization")})
        return web.Response(text=value, status=status) if text else web.json_response(value, status=status)

    async with endpoint(handler) as url:
        client = LuckPermsClient(url + "/api/", "test-secret")
        try:
            yield client, calls
        finally:
            await client.close()


def test_contexts_preserve_multivalue_and_reject_loss():
    contexts = ContextSet.from_dict({"platform": "onebot_v11"}).with_context("role", "member").with_context("role", "admin")
    assert len(contexts.to_pairs()) == 3
    assert ContextSet.from_pairs(contexts.to_pairs()) == contexts
    assert not contexts.is_empty()
    assert ContextSet().is_empty()
    assert ContextSet.from_dict({"user_id": "123"}).to_dict() == {"user_id": "123"}
    with pytest.raises(ValueError):
        contexts.to_dict()
    assert ContextSet.from_pairs([{"key": "x", "value": "y"}] * 2).to_pairs() == [{"key": "x", "value": "y"}]


@pytest.mark.parametrize("pairs", [{}, "x", [{"key": "a"}], [{"key": "a", "value": 1}], [{"key": "", "value": "b"}], [{"key": "a", "value": "b", "extra": "c"}], [{"key": "a", "value": "\n"}]])
def test_context_invalid(pairs):
    with pytest.raises((ValueError, TypeError)):
        ContextSet.from_pairs(pairs)


def test_query_flags_and_node_payloads():
    assert QueryOptions().to_payload() == {"mode": "contextual", "contexts": [], "flags": list(DEFAULT_QUERY_FLAGS)}
    assert QueryOptions(mode="non_contextual", flags=DEFAULT_QUERY_FLAGS[1:]).to_payload()["flags"] == list(DEFAULT_QUERY_FLAGS[1:])
    with pytest.raises(ValueError, match="empty"):
        QueryOptions(flags=())
    for kwargs in ({"mode": "global"}, {"flags": ["include_inherited"]}, {"flags": "resolve_inheritance"},
                   {"flags": ["resolve_inheritance"] * 2}, {"contexts": {}}):
        with pytest.raises((ValueError, TypeError)):
            QueryOptions(**kwargs)
    with pytest.raises(TypeError):
        QueryOptions(include_inherited=True)
    node = PermissionNode.from_payload(NODE)
    assert node.type == "permission"
    assert node.to_payload() == {k: v for k, v in NODE.items() if k != "type"}
    assert PermissionNode("a").to_payload() == {"key": "a", "value": True, "context": []}
    for kwargs in ({"value": 1}, {"value": "false"}, {"expiry": True}, {"expiry": 0}, {"expiry": -1}, {"expiry": 1.5}, {"contexts": {}}, {"type": "unknown"}):
        with pytest.raises(ValueError):
            PermissionNode("a", **kwargs)
    for name in ("applies_in", "is_expired"):
        assert not hasattr(node, name)


@pytest.mark.parametrize("node", [None, {}, {"key": "a"}, {**NODE, "value": 0}, {**NODE, "context": {}}, {**NODE, "type": None}, {**NODE, "expiry": True}])
def test_response_node_strict(node):
    with pytest.raises(BackendProtocolError):
        PermissionNode.from_payload(node)


@pytest.mark.parametrize("value", [True, False, 1, None, "TRUE", "allow", {}, []])
def test_tristate_strict(value):
    with pytest.raises(BackendProtocolError):
        PermissionDecision.from_payload({"result": value})


@pytest.mark.parametrize("result,allowed", [("true", True), ("false", False), ("undefined", False)])
async def test_check_wire_tristate(result, allowed):
    contexts = ContextSet.from_pairs([{"key": "group_id", "value": "123"}, {"key": "role", "value": "member"}, {"key": "role", "value": "admin"}])
    options = QueryOptions(contexts=contexts)
    async with scripted({"result": result, "node": None if result == "undefined" else NODE}) as (client, calls):
        decision = await client.check(UUID, "example.use", options)
        assert decision.allowed is allowed
        assert calls == [{"method": "POST", "path": f"/api/user/{UUID}/permission-check", "query": {},
                          "body": calls[0]["body"], "json": {"permission": "example.use", "queryOptions": options.to_payload()},
                          "authorization": "Bearer test-secret"}]


@pytest.mark.parametrize("method,args,response,status,path", [
    ("get_user", (UUID,), USER, 200, f"/user/{UUID}"),
    ("create_user", (UUID, "Luck"), {"outcomes": ["CLEAN_INSERT"]}, 201, "/user"),
    ("list_users", (), [UUID], 200, "/user"),
    ("get_group", ("admin",), GROUP, 200, "/group/admin"),
    ("create_group", ("admin",), GROUP, 201, "/group"),
    ("list_groups", (), ["admin"], 200, "/group"),
    ("list_tracks", (), ["staff"], 200, "/track"),
    ("get_track", ("staff",), TRACK, 200, "/track/staff"),
    ("create_track", ("staff",), TRACK, 201, "/track"),
    ("search_users", (SearchQuery(group="admin"),), [{"uniqueId": UUID, "results": [NODE]}], 200, "/user/search"),
    ("search_groups", (SearchQuery(key="example.use"),), [{"name": "admin", "results": [NODE]}], 200, "/group/search"),
    ("health", (), {"healthy": True, "details": {"storageSizeBytes": 24576}}, 200, "/health"),
])
async def test_crud_json(method, args, response, status, path):
    async with scripted(response, status) as (client, calls):
        assert await getattr(client, method)(*args) == response
        assert calls[0]["path"] == "/api" + path
        if method == "search_users":
            assert calls[0]["query"] == {"group": "admin"}
        elif method == "search_groups":
            assert calls[0]["query"] == {"key": "example.use"}
        elif method == "create_user":
            assert calls[0]["json"] == {"uniqueId": UUID, "username": "Luck"}
        elif method.startswith("create_"):
            assert calls[0]["json"] == {"name": "admin" if method == "create_group" else "staff"}


@pytest.mark.parametrize("query,params", [
    (SearchQuery(key="example.use"), {"key": "example.use"}),
    (SearchQuery(key_starts_with="example."), {"keyStartsWith": "example."}),
    (SearchQuery(meta_key="userid"), {"metaKey": "userid"}),
    (SearchQuery(node_type="meta"), {"type": "meta"}),
    (SearchQuery(group="admin"), {"group": "admin"}),
])
async def test_search_selector_wire(query, params):
    async with scripted([{"uniqueId": UUID, "results": [NODE]}]) as (client, calls):
        assert await client.search_users(query) == [{"uniqueId": UUID, "results": [NODE]}]
        assert calls[0]["method"] == "GET" and calls[0]["path"] == "/api/user/search"
        assert calls[0]["query"] == params
    found = [{"name": "admin", "results": [NODE]}]
    async with scripted(found) as (client, calls):
        assert await client.search_groups(query) == found
        assert calls[0]["method"] == "GET" and calls[0]["path"] == "/api/group/search"
        assert calls[0]["query"] == params


@pytest.mark.parametrize("kwargs", [
    {}, {"key": "a", "group": "b"}, {"key": ""}, {"group": ""},
    {"node_type": "permission"}, {"node_type": "unknown"}, {"key": "a\n"}, {"key": 1},
])
def test_search_query_requires_one_valid_selector(kwargs):
    # The official parser keeps only the first non-empty selector and silently
    # ignores the rest, so a second selector must be refused here instead.
    with pytest.raises(ValueError):
        SearchQuery(**kwargs)


def test_search_node_types_never_include_plain_permission():
    from nonebot_plugin_onebot_luckperms.backend import SEARCH_NODE_TYPES
    assert "permission" not in SEARCH_NODE_TYPES
    assert SEARCH_NODE_TYPES == {"regex_permission", "inheritance", "prefix", "suffix",
                                 "meta", "weight", "display_name"}


async def test_search_rejects_unsafe_selector_before_any_request():
    async with scripted([]) as (client, calls):
        for bad in (SearchQuery(group="a/b"), SearchQuery(group="a b"), SearchQuery(group="..")):
            with pytest.raises(ValueError):
                await client.search_users(bad)
        with pytest.raises(ValueError):
            await client.search_users("admin")
        with pytest.raises(ValueError):
            await client.search_groups(None)
        assert calls == []


async def test_lookup_maps_both_directions_and_treats_404_as_no_answer():
    found = {"uniqueId": UUID, "username": "654321"}
    async with scripted(found) as (client, calls):
        assert await client.lookup_user(username="654321") == found
        assert calls[0]["method"] == "GET" and calls[0]["path"] == "/api/user/lookup"
        assert calls[0]["query"] == {"username": "654321"}
    async with scripted(found) as (client, calls):
        assert await client.lookup_user(unique_id=UUID) == found
        assert calls[0]["query"] == {"uniqueId": UUID}
    # The official endpoint answers 404 with an empty body both for a missing
    # mapping and for a user whose username is empty; both are normal answers.
    async with scripted("", 404, text=True) as (client, calls):
        assert await client.lookup_user(unique_id=UUID) is None
        assert len(calls) == 1


@pytest.mark.parametrize("kwargs", [{}, {"username": "a", "unique_id": UUID},
                                    {"username": ""}, {"unique_id": "not-a-uuid"},
                                    {"username": "a\n"}])
async def test_lookup_requires_exactly_one_valid_selector(kwargs):
    async with scripted({"uniqueId": UUID, "username": "654321"}) as (client, calls):
        with pytest.raises(ValueError):
            await client.lookup_user(**kwargs)
        assert calls == []


@pytest.mark.parametrize("payload", [{"uniqueId": "bad", "username": "x"},
                                     {"username": "x"}, {"uniqueId": UUID}, []])
async def test_lookup_rejects_malformed_payload(payload):
    async with scripted(payload) as (client, calls):
        with pytest.raises(BackendProtocolError):
            await client.lookup_user(unique_id=UUID)


META = {"meta": {"prefix-color": "red"}, "prefix": "[Admin] ", "primaryGroup": "default"}
ACTION = {"timestamp": 1658428395,
          "source": {"uniqueId": UUID, "name": "Luck"},
          "target": {"uniqueId": UUID, "name": "Notch", "type": "user"},
          "description": "permission set minecraft.command.ban true"}


@pytest.mark.parametrize("kind,subject,path", [
    ("user", UUID, f"/user/{UUID}/meta"),
    ("group", "admin", "/group/admin/meta"),
])
async def test_meta_reads_the_resolved_metadata(kind, subject, path):
    async with scripted(META) as (client, calls):
        assert await client.get_meta(kind, subject) == META
        assert calls[0]["method"] == "GET" and calls[0]["path"] == "/api" + path


@pytest.mark.parametrize("payload", [
    {}, {"meta": None}, {"meta": []}, {"meta": {"": "x"}}, {"meta": {"a": 1}},
    {"meta": {}, "prefix": 1}, {"meta": {}, "suffix": None}, {"meta": {}, "primaryGroup": ""},
])
async def test_meta_response_is_strict(payload):
    async with scripted(payload) as (client, calls):
        with pytest.raises(BackendProtocolError):
            await client.get_meta("user", UUID)


@pytest.mark.parametrize("kwargs,params", [
    ({}, {}),
    ({"source": UUID}, {"source": UUID}),
    ({"user": UUID}, {"user": UUID}),
    ({"group": "admin"}, {"group": "admin"}),
    ({"track": "staff"}, {"track": "staff"}),
    ({"search": "ban"}, {"search": "ban"}),
    ({"page_size": 10, "page_number": 2}, {"pageSize": "10", "pageNumber": "2"}),
    ({"user": UUID, "page_size": 5, "page_number": 1},
     {"user": UUID, "pageSize": "5", "pageNumber": "1"}),
])
async def test_action_query_wire(kwargs, params):
    payload = {"entries": [ACTION], "overallSize": 1}
    async with scripted(payload) as (client, calls):
        assert await client.query_actions(ActionQuery(**kwargs)) == payload
        assert calls[0]["method"] == "GET" and calls[0]["path"] == "/api/action"
        assert calls[0]["query"] == params


@pytest.mark.parametrize("kwargs", [
    {"source": UUID, "user": UUID},
    {"group": "a", "search": "b"},
    {"search": "a", "track": "b"},
    {"page_size": 10},
    {"page_number": 1},
    {"page_size": 0, "page_number": 1},
    {"page_size": 10, "page_number": -1},
    {"page_size": True, "page_number": 1},
    {"page_size": 10, "page_number": "1"},
    {"search": ""},
    {"group": "a\n"},
])
def test_action_query_validation(kwargs):
    # Official parseFilter keeps only the first non-empty filter, and the
    # controller answers a bare 400 when pageSize and pageNumber disagree.
    with pytest.raises(ValueError):
        ActionQuery(**kwargs)


async def test_action_selector_rejected_before_any_request():
    async with scripted({"entries": [], "overallSize": 0}) as (client, calls):
        for kwargs in ({"source": "not-a-uuid"}, {"user": "not-a-uuid"},
                       {"group": "a/b"}, {"track": "a b"}):
            with pytest.raises(ValueError):
                await client.query_actions(ActionQuery(**kwargs))
        with pytest.raises(ValueError):
            await client.query_actions(None)
        assert calls == []


@pytest.mark.parametrize("payload", [
    {}, {"entries": []}, {"entries": {}, "overallSize": 0},
    {"entries": [], "overallSize": -1}, {"entries": [], "overallSize": True},
    {"entries": [{}], "overallSize": 1},
    {"entries": [{**ACTION, "source": {"uniqueId": "bad", "name": "x"}}], "overallSize": 1},
    {"entries": [{**ACTION, "source": {"uniqueId": UUID, "name": ""}}], "overallSize": 1},
    {"entries": [{**ACTION, "target": {"name": "x", "type": "server"}}], "overallSize": 1},
    {"entries": [{**ACTION, "description": ""}], "overallSize": 1},
    {"entries": [{**ACTION, "timestamp": 0}], "overallSize": 1},
    {"entries": [{**ACTION, "timestamp": True}], "overallSize": 1},
])
async def test_action_log_response_is_strict(payload):
    async with scripted(payload) as (client, calls):
        with pytest.raises(BackendProtocolError):
            await client.query_actions(ActionQuery())


@pytest.mark.parametrize("kind,subject", [("user", UUID), ("group", "admin")])
async def test_exact_nodes_wire(kind, subject):
    node = PermissionNode.from_payload(NODE)
    async with scripted([NODE]) as (client, calls):
        assert await client.get_nodes(kind, subject) == [node]
        assert await client.add_nodes(kind, subject, [node], "replace_existing_if_duration_longer") == [node]
        assert await client.replace_nodes(kind, subject, [node]) == [node]
        assert [c["method"] for c in calls] == ["GET", "PATCH", "PUT"]
        assert calls[1]["json"] == [node.to_payload()]
        assert calls[1]["query"] == {"temporaryNodeMergeStrategy": "replace_existing_if_duration_longer"}
        assert calls[2]["json"] == [node.to_payload()]
    async with scripted("ok", text=True) as (client, calls):
        await client.remove_nodes(kind, subject, [])
        assert calls == []
        await client.remove_nodes(kind, subject, [node])
        await client.clear_nodes(kind, subject)
        assert calls[0]["method"] == "DELETE" and calls[0]["json"] == [node.to_payload()]
        assert calls[1]["method"] == "DELETE" and calls[1]["body"] == b""
    async with scripted([]) as (client, calls):
        assert await client.replace_nodes(kind, subject, []) == []
        assert calls[0]["json"] == []


@pytest.mark.parametrize("method,args,http,path,status", [
    ("delete_user", (UUID,), "DELETE", f"/user/{UUID}", 200),
    ("delete_group", ("admin",), "DELETE", "/group/admin", 200),
    ("delete_track", ("staff",), "DELETE", "/track/staff", 200),
    ("update_track", ("staff", ["default", "admin"]), "PATCH", "/track/staff", 200),
    ("push_update", (), "POST", "/messaging/update", 202),
    ("push_update", (UUID,), "POST", f"/messaging/update/{UUID}", 202),
])
async def test_controller_text_ack(method, args, http, path, status):
    async with scripted("ok", status, text=True) as (client, calls):
        assert await getattr(client, method)(*args) is None
        assert calls[0]["method"] == http and calls[0]["path"] == "/api" + path
        if method == "update_track":
            assert calls[0]["json"] == {"groups": ["default", "admin"]}


@pytest.mark.parametrize("operation", ["promote", "demote"])
async def test_track_move_wire(operation):
    contexts = ContextSet.from_dict({"group_id": "123"})
    result = {"success": True, "status": "success", "groupFrom": "default", "groupTo": "admin"}
    async with scripted(result) as (client, calls):
        assert await getattr(client, operation)(UUID, "staff", contexts) == result
        assert calls[0]["path"] == f"/api/user/{UUID}/{operation}"
        assert calls[0]["json"] == {"track": "staff", "context": contexts.to_pairs()}


@pytest.mark.parametrize("status", [301, 302, 307, 308, 400, 401, 403, 404, 409, 429, 500, 501, 503])
async def test_http_error_is_sanitized(status):
    async with scripted("remote-body-test-secret", status, text=True) as (client, calls):
        with pytest.raises(BackendHTTPError) as error:
            await client.get_user(UUID)
        assert error.value.status == status
        assert "test-secret" not in str(error.value)
        assert "remote-body" not in str(error.value)
        assert len(calls) == 1


async def test_redirect_does_not_forward_credentials():
    leaked = []

    async def destination(request):
        leaked.append(dict(request.headers))
        return web.json_response(USER)

    async with endpoint(destination) as other:
        async def redirect(request):
            return web.Response(status=307, headers={"Location": other + "/stolen"})
        async with endpoint(redirect) as origin:
            client = LuckPermsClient(origin, "test-secret")
            try:
                with pytest.raises(BackendHTTPError):
                    await client.get_user(UUID)
            finally:
                await client.close()
    assert leaked == []


@pytest.mark.parametrize("payload", [None, {}, [], {"result": True}, {"result": "true", "node": {}}, {"result": "false", "node": {**NODE, "expiry": 0}}])
async def test_bad_check_response(payload):
    async with scripted(payload) as (client, calls):
        with pytest.raises(BackendProtocolError):
            await client.check(UUID, "a", QueryOptions())


async def test_bad_json_mime_and_ack():
    async with scripted("{bad", text=True) as (client, calls):
        with pytest.raises(BackendProtocolError):
            await client.health()
        with pytest.raises(BackendProtocolError):
            await client.delete_user(UUID)
    async def bad_json(request):
        return web.Response(text="{bad", content_type="application/json")
    async with endpoint(bad_json) as url:
        client = LuckPermsClient(url)
        try:
            with pytest.raises(BackendProtocolError):
                await client.health()
        finally:
            await client.close()


@pytest.mark.parametrize("url", ["", "ftp://localhost", "http://user:secret@localhost", "http://localhost?key=secret", "http://localhost#secret", "http://localhost:0", "http://localhost:99999", "http://localhost/a/../b", "http://localhost/%2e%2e", "http://localhost\\evil", "http://localhost/\n", "//localhost"])
def test_unsafe_url_rejected_without_echo(url):
    with pytest.raises(ValueError) as error:
        LuckPermsClient(url)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("timeout", [0, -1, True, float("nan"), float("inf"), "10"])
def test_timeout_validation(timeout):
    with pytest.raises(ValueError):
        LuckPermsClient("http://localhost", timeout=timeout)


async def test_transport_timeout_disconnect_and_no_write_retry():
    count = 0
    async def broken(request):
        nonlocal count
        count += 1
        request.transport.close()
        return web.Response(text="ok")
    async with endpoint(broken) as url:
        client = LuckPermsClient(url, "test-secret")
        try:
            for method, args in [("delete_user", (UUID,)), ("replace_nodes", ("user", UUID, [])), ("create_group", ("a",))]:
                before = count
                with pytest.raises(BackendError) as error:
                    await getattr(client, method)(*args)
                assert count == before + 1
                assert "test-secret" not in str(error.value) and error.value.__cause__ is None
        finally:
            await client.close()
    async def slow(request):
        await asyncio.sleep(0.08)
        return web.json_response({"healthy": True, "details": {}})
    async with endpoint(slow) as url:
        client = LuckPermsClient(url, timeout=0.01)
        try:
            with pytest.raises(BackendError):
                await client.health()
        finally:
            await client.close()


async def test_no_python_result_cache():
    # Scripted responses change between calls; no engine is implemented here.
    fixtures = iter([{"result": "true", "node": NODE}, {"result": "false", "node": NODE},
                     {"result": "undefined", "node": None}])
    received = []
    async def handler(request):
        received.append(await request.json())
        return web.json_response(next(fixtures))
    async with endpoint(handler) as url:
        client = LuckPermsClient(url)
        try:
            assert (await client.check(UUID, "a", QueryOptions(contexts=ContextSet.from_dict({"group_id": "1"})))).allowed
            assert not (await client.check(UUID, "a", QueryOptions(contexts=ContextSet.from_dict({"group_id": "2"})))).allowed
            assert not (await client.check(UUID, "a", QueryOptions(contexts=ContextSet.from_dict({"group_id": "1"})))).allowed
            assert len(received) == 3
            assert received[0]["queryOptions"]["contexts"] != received[1]["queryOptions"]["contexts"]
        finally:
            await client.close()


@pytest.mark.parametrize("method,args,payload", [
    ("health", (), {"healthy": "true", "details": {}}),
    ("health", (), {"healthy": True}),
    ("health", (), {"health": True, "details": {}}),
    ("health", (), {"healthy": 1, "details": {}}),
    ("get_user", (UUID,), {**USER, "nodes": {}}),
    ("get_group", ("admin",), {**GROUP, "metadata": {}}),
    ("list_users", (), ["bad"]),
    ("get_track", ("staff",), {"name": "staff", "groups": "admin"}),
    ("create_user", (UUID, "Luck"), {"outcomes": ["bad"]}),
    ("create_user", (UUID, "Luck"), {"outcomes": ["clean_insert"]}),
    ("promote", (UUID, "staff", ContextSet()), {"success": True, "status": "SUCCESS"}),
    ("get_nodes", ("user", UUID), [{**NODE, "type": "PERMISSION"}]),
    ("promote", (UUID, "staff", ContextSet()), {"success": 1, "status": "success"}),
    ("search_users", (SearchQuery(group="admin"),), [{"uniqueId": UUID, "results": {}}]),
    ("search_groups", (SearchQuery(key="a"),), [{"name": "admin", "results": {}}]),
    ("search_groups", (SearchQuery(key="a"),), [{"name": "bad name", "results": [NODE]}]),
    ("search_groups", (SearchQuery(key="a"),), {"name": "admin"}),
])
async def test_bad_entity_responses(method, args, payload):
    async with scripted(payload) as (client, calls):
        with pytest.raises(BackendProtocolError):
            await getattr(client, method)(*args)


@pytest.mark.parametrize("raw", ['{"result":"false","result":"true"}', '{"result":"true","node":NaN}'])
async def test_ambiguous_json_is_rejected(raw):
    async def handler(request):
        return web.Response(text=raw, content_type="application/json")
    async with endpoint(handler) as url:
        client = LuckPermsClient(url)
        try:
            with pytest.raises(BackendProtocolError):
                await client.check(UUID, "a", QueryOptions())
        finally:
            await client.close()


async def test_response_size_limit():
    async def handler(request):
        return web.Response(body=b' ' * (2 * 1024 * 1024 + 1), content_type="application/json")
    async with endpoint(handler) as url:
        client = LuckPermsClient(url)
        try:
            with pytest.raises(BackendProtocolError, match="size"):
                await client.health()
        finally:
            await client.close()


async def test_cancellation_close_does_not_resurrect():
    entered = asyncio.Event()
    release = asyncio.Event()
    async def handler(request):
        entered.set()
        await release.wait()
        return web.json_response({"healthy": True, "details": {}})
    async with endpoint(handler) as url:
        client = LuckPermsClient(url)
        task = asyncio.create_task(client.health())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await client.close()
        release.set()
        with pytest.raises(BackendError, match="closed"):
            await client.health()
        assert client._session is None


async def test_lifecycle_runtime_and_invalid_requests():
    client = LuckPermsClient("http://127.0.0.1:1")
    await client.start()
    first = client._session
    await client.start()
    assert first is client._session
    assert not first._retry_connection
    set_backend(client)
    assert get_backend() is client
    set_backend(None)
    assert get_backend() is None
    with pytest.raises(TypeError):
        set_backend(object())
    for coro in [client.check(UUID, "a", {}), client.get_user("not-uuid"), client.get_group("../a"),
                 client.get_nodes("track", "x"), client.get_group("a" * 37), client.get_track("a b"),
                 client.create_user(UUID, "a" * 17), client.add_nodes("user", UUID, [{}]),
                 client.add_nodes("user", UUID, [], "bad"), client.update_track("x", "abc")]:
        with pytest.raises((ValueError, TypeError)):
            await coro
    await client.close()
    assert first.closed
    await client.close()
    with pytest.raises(BackendError, match="closed"):
        await client.health()
    assert client._session is None
    await client.start()
    assert client._session is not first
    await client.close()


@pytest.mark.parametrize('method,args,status,phase,category',[
    ('health',(),403,'health','backend_auth'),
    ('check',(UUID,'a',QueryOptions()),401,'permission_check','backend_auth'),
    ('add_nodes',('user',UUID,[]),409,'add','http'),
    ('remove_nodes',('user',UUID,[PermissionNode('a')]),503,'remove','http'),
])
async def test_fault_preserves_rest_operation_phase(method,args,status,phase,category):
    async with scripted('Bearer TOPSECRET https://u:p@evil/',status,text=True) as (client,calls):
        with pytest.raises(BackendHTTPError) as caught:
            await getattr(client,method)(*args)
        assert (caught.value.fault.category,caught.value.fault.phase,caught.value.fault.source) == (category,phase,'rest')
        assert caught.value.fault.status == status and 'TOPSECRET' not in repr(vars(caught.value))
        assert len(calls) == 1


async def test_wire_validation_fault_is_permission_check_not_write():
    async with scripted({'result':True}) as (client,calls):
        with pytest.raises(BackendProtocolError) as caught:
            await client.check(UUID,'a',QueryOptions())
        assert caught.value.fault.category == 'protocol' and caught.value.fault.phase == 'permission_check'
