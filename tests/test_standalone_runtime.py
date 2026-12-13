"""Deterministic managed lifecycle tests: no real Java or official download."""
import asyncio
import hashlib
import io
import json
from types import SimpleNamespace
import zipfile
from unittest.mock import AsyncMock

from aiohttp import web
import pytest

from nonebot_plugin_onebot_luckperms.config import OBLPConfig
from nonebot_plugin_onebot_luckperms.standalone import runtime
from nonebot_plugin_onebot_luckperms.standalone import loader


def jar_bytes(extra=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as jar:
        jar.writestr("extension.json", json.dumps({"class": "org.oblp.editorbridge.EditorBridgeExtension"}))
        for name in ("EditorBridgeExtension", "LpProfile", "BridgeServer"):
            jar.writestr("org/oblp/editorbridge/" + name + ".class", b"synthetic test fixture")
        if extra:
            jar.writestr(extra, b"not executable")
    return output.getvalue()


@pytest.fixture
def rig(monkeypatch, tmp_path):
    raw = jar_bytes()
    bridge = loader.BridgeResource("editor-bridge-lp-5.5.93.jar", hashlib.sha256(raw).hexdigest(), raw)
    rest_raw = b"verified rest fixture"
    rest = SimpleNamespace(size=len(rest_raw), sha256=hashlib.sha256(rest_raw).hexdigest())
    spec = SimpleNamespace(version="5.5.93", standalone=object(), rest=rest)
    calls = []
    owners = []
    monkeypatch.setattr(runtime, "resolve_version", lambda version: spec if version == "5.5.93" else (_ for _ in ()).throw(ValueError("unsupported")))
    monkeypatch.setattr(runtime, "ensure_bridge_resource", AsyncMock(return_value=bridge))
    java = AsyncMock(return_value=21)
    monkeypatch.setattr(runtime, "check_java_version", java)

    async def download(pin, cache, **kwargs):
        calls.append(pin)
        target = cache / ("rest.jar" if pin is rest else "standalone.jar")
        target.write_bytes(rest_raw if pin is rest else b"not executed")
        return target
    monkeypatch.setattr(runtime, "ensure_cached_artifact", download)

    class FakeProcess:
        alive = False
        state = "new"
        def __init__(self):
            self.closed = 0
            owners.append(self)
        async def start(self, jar, cwd, java_command, env, **kwargs):
            self.alive = True
            self.state = "running"
            self.env = env
            self.cwd = cwd
            return self
        async def close(self, timeout):
            self.alive = False
            self.state = "closed"
            self.closed += 1
        async def wait_closed(self):
            assert self.state == "closed"
    monkeypatch.setattr(runtime, "ManagedJavaProcess", FakeProcess)
    config = OBLPConfig(oblp_backend_mode="managed", oblp_standalone_startup_timeout=1)
    owner = runtime.ManagedStandalone(config, tmp_path / "cache", tmp_path / "managed")
    return SimpleNamespace(owner=owner, config=config, calls=calls, owners=owners, java=java, spec=spec, bridge=bridge)


async def ready(self, version):
    assert version == "5.5.93"


@pytest.fixture
def health_http(rig, monkeypatch):
    """Fake HTTP only, not an official permission engine or JVM integration.

    Models the known official REST registration window, not proof that this
    window caused a particular CI failure. Bridge health gates all REST probes;
    response sequences keep startup retries and fatal statuses deterministic.
    """
    replies = {"rest": [], "bridge": []}
    requests = []
    requested = asyncio.Event()

    class Response:
        def __init__(self, status, body):
            self.status = status
            self.content_type = "application/json"
            self.raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.content = self
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def iter_chunked(self, size):
            yield self.raw

    class Session:
        def __init__(self, *, timeout, trust_env):
            assert trust_env is False
            assert timeout.total == min(2.0, rig.owner.config.oblp_request_timeout)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        def get(self, url, *, headers, allow_redirects):
            owner = rig.owner
            name = "rest" if url == owner._rest_url + "/health" else "bridge"
            base = owner._rest_url if name == "rest" else owner._bridge_url
            key = owner._rest_key if name == "rest" else owner._bridge_key
            assert url == base + "/health" and base.startswith("http://127.0.0.1:")
            assert headers == {"Authorization": "Bearer " + key}
            assert allow_redirects is False
            child = rig.owners[0]
            env_key = "LUCKPERMS_REST_AUTH_KEYS" if name == "rest" else "OBLP_EDITOR_BRIDGE_KEY"
            assert key == child.env[env_key]
            assert owner._rest_key != owner._bridge_key
            requests.append(name)
            requested.set()
            sequence = replies[name]
            assert sequence, f"Unexpected {name} request"
            status, body = sequence.pop(0) if len(sequence) > 1 else sequence[0]
            return Response(status, body)

    monkeypatch.setattr(runtime.aiohttp, "ClientSession", Session)
    rest = {"healthy": True, "details": {}}
    bridge = {"healthy": True, "version": "2", "mode": "trust_realtime",
              "luckPermsVersion": "5.5.93", "profile": "lp-5.5.93"}
    replies["rest"] = [(200, rest)]
    replies["bridge"] = [(200, bridge)]
    return SimpleNamespace(replies=replies, requests=requests, requested=requested,
                           rest=rest, bridge=bridge, session=Session)


@pytest.fixture
async def health_registration(rig, monkeypatch):
    """Controlled local HTTP model; not an official JVM/CI-root-cause proof."""
    official_ready, bridge_unready_polled = asyncio.Event(), asyncio.Event()
    requests, runners = [], []
    original = runtime.ManagedStandalone._wait_ready

    async def local_health(self, version):
        async def bridge(request):
            assert request.headers["Authorization"] == "Bearer " + self._bridge_key
            healthy = official_ready.is_set()
            requests.append(("bridge", healthy))
            if requests.count(("bridge", False)) >= 2:
                bridge_unready_polled.set()
            return web.json_response({"healthy": healthy, "version": "2", "mode": "trust_realtime",
                                      "luckPermsVersion": version, "profile": "lp-" + version})

        async def rest(request):
            assert request.headers["Authorization"] == "Bearer " + self._rest_key
            # A probe before official initialization would hit the unsafe logger/
            # route registration window and return 500, not a retryable response.
            status = 200 if official_ready.is_set() else 500
            requests.append(("rest", status))
            return (web.json_response({"healthy": True, "details": {}}) if status == 200
                    else web.Response(status=500))

        for name, handler in (("_rest_url", rest), ("_bridge_url", bridge)):
            app = web.Application()
            app.router.add_get("/health", handler)
            runner = web.AppRunner(app)
            await runner.setup()
            runners.append(runner)
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            setattr(self, name, "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1]))
        await original(self, version)

    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", local_health)
    try:
        yield SimpleNamespace(official_ready=official_ready, bridge_unready_polled=bridge_unready_polled,
                              requests=requests)
    finally:
        for runner in runners:
            await runner.cleanup()


async def test_bridge_running_barrier_prevents_unsafe_rest_registration_probe(rig, health_registration):
    task = asyncio.create_task(rig.owner.start())
    try:
        # Patience, not semantics: the assertions below are structural, and the
        # server only degrades to a bridge-less start after bridge_probe_window
        # (15s). A loaded runner can starve the first poll well past 0.8s.
        await asyncio.wait_for(health_registration.bridge_unready_polled.wait(), 5.0)
        assert not task.done()
        assert all(endpoint == "bridge" and healthy is False
                   for endpoint, healthy in health_registration.requests)
        assert not health_registration.official_ready.is_set()
        health_registration.official_ready.set()
        await task
        assert rig.owner.state == "ready"
        assert health_registration.requests[-2:] == [("bridge", True), ("rest", 200)]
        assert sum(endpoint == "rest" for endpoint, _ in health_registration.requests) == 1
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await rig.owner.close()
    assert rig.owners[0].state == "closed" and rig.owner._lease.file is None


def test_ctor_has_no_io_or_secrets(rig):
    assert not rig.owner.data_dir.exists()
    assert not rig.owner.cache_dir.exists()
    assert not rig.calls and not rig.owners and not rig.java.called
    assert rig.owner._rest_key is None
    for name in ("rest_url", "rest_api_key", "bridge_url", "bridge_key"):
        with pytest.raises(runtime.ManagedStandaloneError):
            getattr(rig.owner, name)


@pytest.mark.parametrize("endpoint", ["rest", "bridge"])
@pytest.mark.parametrize("status", [404, 503])
async def test_startup_not_ready_status_then_ready(rig, health_http, endpoint, status):
    body = getattr(health_http, endpoint)
    health_http.replies[endpoint] = [(status, b"not parsed or trusted"), (200, body)]
    await rig.owner.start()
    assert rig.owner.state == "ready"
    assert health_http.requests.count(endpoint) == 2
    await rig.owner.close()
    assert rig.owners[0].state == "closed" and rig.owner._lease.file is None


@pytest.mark.parametrize("endpoint", ["rest", "bridge"])
async def test_valid_unhealthy_body_still_polls(rig, health_http, endpoint):
    body = getattr(health_http, endpoint)
    health_http.replies[endpoint] = [(200, {**body, "healthy": False}), (200, body)]
    await rig.owner.start()
    assert rig.owner.state == "ready" and health_http.requests.count(endpoint) == 2
    if endpoint == "bridge":
        assert health_http.requests == ["bridge", "bridge", "rest"]
    await rig.owner.close()


@pytest.mark.parametrize("endpoint", ["rest", "bridge"])
@pytest.mark.parametrize("status", [401, 403, 301, 302, 307, 400, 405, 418, 500, 502, 504, 599])
async def test_non_transient_status_fails_without_retry(rig, health_http, endpoint, status):
    health_http.replies[endpoint] = [(status, b"untrusted response")]
    with pytest.raises(runtime.ManagedStandaloneError, match="authentication/status"):
        await rig.owner.start()
    assert health_http.requests == (["bridge", "rest"] if endpoint == "rest" else ["bridge"])
    assert health_http.requests.count(endpoint) == 1
    assert rig.owner.state == "failed"
    assert rig.owners[0].state == "closed" and rig.owners[0].closed == 1
    assert rig.owner._lease.file is None


@pytest.mark.parametrize("body", [b"not json", [], {"healthy": "yes", "details": {}},
                                  {"healthy": True, "details": []}])
async def test_malformed_rest_after_bridge_ready_fails_without_retry(rig, health_http, body):
    health_http.replies["rest"] = [(200, body)]
    with pytest.raises(runtime.ManagedStandaloneError, match="Malformed"):
        await rig.owner.start()
    assert health_http.requests == ["bridge", "rest"]
    assert rig.owners[0].state == "closed" and rig.owner._lease.file is None


@pytest.mark.parametrize("healthy", [True, False])
@pytest.mark.parametrize("changes", [{"healthy": "yes"}, {"version": "3"},
                                    {"mode": "other"}, {"luckPermsVersion": "5.5.15"},
                                    {"profile": "lp-5.5.15"}, {"profile": None}])
async def test_bridge_profile_malformed_fails_without_retry(rig, health_http, changes, healthy):
    health_http.replies["bridge"] = [(200, {**health_http.bridge, "healthy": healthy, **changes})]
    with pytest.raises(runtime.ManagedStandaloneError, match="version/profile mismatch"):
        await rig.owner.start()
    assert health_http.requests == ["bridge"]
    assert rig.owners[0].state == "closed" and rig.owner._lease.file is None


@pytest.mark.parametrize("body", [b"not json", [], {}, {"healthy": None}, {"healthy": 0},
                                   {"healthy": 1}, {"healthy": "false"},
                                   {"healthy": False, "version": 2},
                                   {"healthy": False, "mode": None},
                                   {"healthy": False, "luckPermsVersion": None},
                                   {"healthy": False, "profile": []}])
async def test_bridge_schema_invalid_is_fatal_before_rest(rig, health_http, body):
    # Missing healthy must not default to not-ready; false never masks a bad
    # version/mode/profile or a non-boolean schema field.
    value = {**health_http.bridge, **body} if isinstance(body, dict) and body else body
    health_http.replies["bridge"] = [(200, value)]
    with pytest.raises(runtime.ManagedStandaloneError):
        await rig.owner.start()
    assert health_http.requests == ["bridge"]
    assert rig.owners[0].state == "closed" and rig.owners[0].closed == 1
    assert rig.owner._lease.file is None


async def test_bridge_unhealthy_uses_existing_budget_without_rest(rig, health_http, monkeypatch):
    rig.owner.config.oblp_standalone_startup_timeout = 0.12
    health_http.replies["bridge"] = [(200, {**health_http.bridge, "healthy": False})]
    health_http.replies["rest"] = [(500, b"unsafe registration window")]
    budgets = []
    original_wait_for = runtime.asyncio.wait_for
    async def observed_wait_for(awaitable, timeout):
        budgets.append(timeout)
        return await original_wait_for(awaitable, timeout)
    monkeypatch.setattr(runtime.asyncio, "wait_for", observed_wait_for)
    with pytest.raises(asyncio.TimeoutError):
        await rig.owner.start()
    assert budgets == [0.12, 0.12]
    assert len(health_http.requests) >= 2 and set(health_http.requests) == {"bridge"}
    assert rig.owners[0].state == "closed" and rig.owner._lease.file is None
    assert rig.owner._rest_key is None and rig.owner._bridge_key is None


@pytest.mark.parametrize("phase", ["before_bridge", "bridge", "rest", "bridge_not_ready", "rest_not_ready"])
async def test_owned_exit_at_readiness_boundaries_is_fatal(rig, health_http, monkeypatch, phase):
    original_start = runtime.ManagedJavaProcess.start
    original_health = runtime.ManagedStandalone._health
    async def start(self, *args, **kwargs):
        await original_start(self, *args, **kwargs)
        if phase == "before_bridge":
            self.alive = False
        return self
    async def health(self, session, url, key):
        endpoint = "bridge" if url == self._bridge_url else "rest"
        if phase == endpoint + "_not_ready":
            self._process.alive = False
            health_http.replies[endpoint] = [(404, b"initializing")]
        result = await original_health(self, session, url, key)
        if phase == endpoint:
            self._process.alive = False
        return result
    monkeypatch.setattr(runtime.ManagedJavaProcess, "start", start)
    monkeypatch.setattr(runtime.ManagedStandalone, "_health", health)
    with pytest.raises(runtime.ManagedStandaloneError, match="Owned Standalone exited"):
        await rig.owner.start()
    expected = [] if phase == "before_bridge" else (["bridge", "rest"] if phase.startswith("rest") else ["bridge"])
    assert health_http.requests == expected
    assert rig.owners[0].state == "closed" and rig.owner._lease.file is None


@pytest.mark.parametrize("endpoint", ["rest", "bridge"])
@pytest.mark.parametrize("status", [404, 503])
async def test_always_not_ready_uses_existing_deadline_and_confirmed_cleanup(
        rig, health_http, monkeypatch, endpoint, status):
    rig.owner.config.oblp_standalone_startup_timeout = 0.12
    health_http.replies[endpoint] = [(status, b"initializing forever")]
    budgets = []
    original_wait_for = runtime.asyncio.wait_for
    async def observed_wait_for(awaitable, timeout):
        budgets.append(timeout)
        return await original_wait_for(awaitable, timeout)
    monkeypatch.setattr(runtime.asyncio, "wait_for", observed_wait_for)
    with pytest.raises(asyncio.TimeoutError):
        await rig.owner.start()
    # Exactly the existing lease and combined spawn + readiness budgets, not
    # a new timeout for health or a timeout reset after each transient response.
    assert budgets == [0.12, 0.12]
    assert health_http.requests.count(endpoint) >= 2
    assert rig.owner.state == "failed" and rig.owners[0].state == "closed"
    assert rig.owner._lease.file is None and not rig.owner._lease.locked
    assert rig.owner._rest_key is None and rig.owner._bridge_key is None


async def test_transient_timeout_retains_lease_until_process_confirmed_closed(
        rig, health_http, monkeypatch):
    rig.owner.config.oblp_standalone_startup_timeout = 0.06
    health_http.replies["rest"] = [(404, b"initializing forever")]
    confirmed = asyncio.Event()
    async def pending_close(self, timeout):
        self.alive = False
        self.state = "stopping"
        raise runtime.ManagedStandaloneError("process closure pending")
    async def wait_closed(self):
        await confirmed.wait()
        self.state = "closed"
    monkeypatch.setattr(runtime.ManagedJavaProcess, "close", pending_close)
    monkeypatch.setattr(runtime.ManagedJavaProcess, "wait_closed", wait_closed)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await rig.owner.start()
        assert rig.owners[0].state == "stopping"
        assert rig.owner._lease.locked and rig.owner._lease.file is not None
        assert rig.owner._rest_key is not None
    finally:
        confirmed.set()
        if rig.owner._lease_observer is not None:
            await rig.owner._lease_observer
    assert rig.owners[0].state == "closed"
    assert not rig.owner._lease.locked and rig.owner._lease.file is None
    assert rig.owner._rest_key is None and rig.owner._bridge_key is None


async def test_fresh_owner_health_uses_fresh_keys(rig, health_http):
    await rig.owner.start()
    old_keys = (rig.owner.rest_api_key, rig.owner.bridge_key)
    await rig.owner.close()
    rig.owner = runtime.ManagedStandalone(rig.config, rig.owner.cache_dir, rig.owner.data_dir)
    # The fake HTTP contract verifies each request against this owner's spawn env.
    # Select its process rather than the earlier, already closed owner.
    rig.owners.clear()
    await rig.owner.start()
    try:
        assert old_keys[0] != rig.owner.rest_api_key
        assert old_keys[1] != rig.owner.bridge_key
    finally:
        await rig.owner.close()


async def test_spawn_and_not_ready_share_deadline(rig, health_http, monkeypatch):
    rig.owner.config.oblp_standalone_startup_timeout = 0.10
    original_start = runtime.ManagedJavaProcess.start
    async def slow_spawn(self, *args, **kwargs):
        await asyncio.sleep(0.07)
        return await original_start(self, *args, **kwargs)
    monkeypatch.setattr(runtime.ManagedJavaProcess, "start", slow_spawn)
    health_http.replies["rest"] = [(404, b"initializing"), (200, health_http.rest)]
    with pytest.raises(asyncio.TimeoutError):
        await rig.owner.start()
    # A separate readiness budget would allow the second (ready) response.
    assert health_http.requests == ["bridge", "rest"]
    assert rig.owners[0].state == "closed" and rig.owner._lease.file is None


@pytest.mark.parametrize("endpoint", ["rest", "bridge"])
async def test_cancel_during_transient_health_cleans_owner(rig, health_http, endpoint):
    health_http.replies[endpoint] = [(404, b"initializing")]
    task = asyncio.create_task(rig.owner.start())
    await health_http.requested.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rig.owner.state == "failed" and rig.owners[0].state == "closed"
    assert rig.owner._lease.file is None and not rig.owner._lease.locked


@pytest.mark.parametrize("endpoint", ["rest", "bridge"])
@pytest.mark.parametrize("status", [404, 503])
async def test_health_after_ready_propagates_typed_signal_without_retry(
        rig, health_http, endpoint, status):
    await rig.owner.start()
    health_http.requests.clear()
    health_http.replies[endpoint] = [(status, b"not ready again")]
    url = rig.owner.rest_url if endpoint == "rest" else rig.owner.bridge_url
    key = rig.owner.rest_api_key if endpoint == "rest" else rig.owner.bridge_key
    try:
        async with health_http.session(timeout=runtime.aiohttp.ClientTimeout(
                total=min(2.0, rig.owner.config.oblp_request_timeout)), trust_env=False) as session:
            with pytest.raises(runtime._ManagedNotReady) as caught:
                await rig.owner._health(session, url, key)
        assert caught.value.status == status and caught.value.endpoint == "/health"
        assert key not in str(caught.value) and url not in str(caught.value)
        assert health_http.requests == [endpoint]
    finally:
        await rig.owner.close()


async def test_start_install_env_and_close(rig, monkeypatch):
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", ready)
    assert await rig.owner.start() is rig.owner
    assert rig.calls == [rig.spec.standalone, rig.spec.rest]
    child = rig.owners[0]
    assert child.cwd == rig.owner.data_dir
    assert child.env["LUCKPERMS_REST_AUTH"] == "true"
    assert child.env["LUCKPERMS_REST_AUTH_KEYS"] == rig.owner.rest_api_key
    assert child.env["LUCKPERMS_REST_HTTP_ADDRESS"] == "127.0.0.1"
    assert "LUCKPERMS_REST_HTTP_HOST" not in child.env
    assert "LUCKPERMS_REST_KEYS" not in child.env
    assert child.env["OBLP_EDITOR_BRIDGE_KEY"] == rig.owner.bridge_key
    assert child.env["OBLP_EDITOR_BRIDGE_LISTEN"] == "127.0.0.1"
    assert rig.owner.rest_api_key != rig.owner.bridge_key
    assert rig.owner.rest_url != rig.owner.bridge_url
    assert (rig.owner.data_dir / "data/extensions" / rig.bridge.filename).read_bytes() == rig.bridge.content
    await rig.owner.close()
    await rig.owner.close()
    assert not child.alive and rig.owner._lease.file is None
    with pytest.raises(runtime.ManagedStandaloneError):
        _ = rig.owner.rest_api_key


async def test_unsupported_before_io(rig):
    rig.owner.config.oblp_standalone_version = "latest-compatible"
    with pytest.raises(ValueError):
        await rig.owner.start()
    assert not rig.owner.data_dir.exists() and not rig.java.called and not rig.calls


async def test_latest_resolves_before_any_local_provisioning(rig, monkeypatch):
    """`latest` resolves live, so nothing local may run until discovery answers."""
    rig.owner.config.oblp_standalone_version = "latest"
    entered = asyncio.Event()

    async def discover_and_stop(*args, **kwargs):
        entered.set()
        raise _ProvisioningReached

    monkeypatch.setattr(runtime, "resolve_latest_async", discover_and_stop)
    with pytest.raises(_ProvisioningReached):
        await rig.owner.start()
    assert entered.is_set()
    assert not rig.java.called and not rig.calls


class _ProvisioningReached(Exception):
    """Sentinel: startup reached artifact provisioning."""


async def test_missing_bridge_does_not_stop_provisioning(rig, monkeypatch):
    """A bridge failure removes the editor only; Java and downloads still run."""
    monkeypatch.setattr(runtime, "ensure_bridge_resource", AsyncMock(side_effect=loader.BridgeResourceError("missing")))
    # Stop once provisioning is reached: that alone proves the bridge failure did
    # not abort startup. The readiness probe needs a health server this rig lacks.
    async def stop_at_download(*args, **kwargs):
        raise _ProvisioningReached
    monkeypatch.setattr(runtime, "ensure_cached_artifact", stop_at_download)
    with pytest.raises(_ProvisioningReached):
        await rig.owner.start()
    assert rig.java.called
    assert rig.owner.bridge_fault is not None


async def test_java_failure_before_download(rig):
    rig.java.side_effect = RuntimeError("no java")
    with pytest.raises(RuntimeError, match="no java"):
        await rig.owner.start()
    assert not rig.calls and not rig.owner.data_dir.exists()


async def test_start_admission_and_cancel_cleanup(rig, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async def blocked(self, version):
        entered.set()
        await release.wait()
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", blocked)
    task = asyncio.create_task(rig.owner.start())
    await entered.wait()
    with pytest.raises(runtime.ManagedStandaloneError, match="already starting"):
        await rig.owner.start()
    with pytest.raises(runtime.ManagedStandaloneError):
        _ = rig.owner.rest_url
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not rig.owners[0].alive and rig.owner._lease.file is None


async def test_timeout_owned_cleanup(rig, monkeypatch):
    rig.owner.config.oblp_standalone_startup_timeout = 0.1
    async def blocked(self, version):
        await asyncio.Event().wait()
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", blocked)
    with pytest.raises(asyncio.TimeoutError):
        await rig.owner.start()
    assert not rig.owners[0].alive and rig.owner._lease.file is None


async def test_empty_data_lease_initializes_only_after_real_os_lock(tmp_path, monkeypatch):
    path = tmp_path / "empty-managed.lock"
    path.touch()
    lease = runtime._DataLease(path)
    original_fdopen = runtime.os.fdopen
    writes = []
    class ObservedFile:
        def __init__(self, file):
            self.file = file
        def __getattr__(self, name):
            return getattr(self.file, name)
        def write(self, data):
            assert lease.locked, "Initialization must follow OS lock ownership"
            writes.append(data)
            return self.file.write(data)
    monkeypatch.setattr(runtime.os, "fdopen", lambda *a, **kw: ObservedFile(original_fdopen(*a, **kw)))
    try:
        await lease.acquire()
        assert lease.locked and writes == [b"\0"]
    finally:
        lease.release()
    assert path.read_bytes() == b"\0" and lease.file is None


async def test_data_lease_stale_zero_size_never_writes_before_ownership(tmp_path, monkeypatch):
    # Real OS lock is the barrier. A stale fstat models size zero observed before
    # another owner initialized/locked byte zero; no lock API is mocked here.
    path = tmp_path / "race-managed.lock"
    owner = runtime._DataLease(path)
    await owner.acquire()
    contender = runtime._DataLease(path)
    original_fstat, original_fdopen = runtime.os.fstat, runtime.os.fdopen
    writes = []
    def stale_size(fd):
        info = original_fstat(fd)
        return SimpleNamespace(st_mode=info.st_mode, st_size=0)
    class ObservedFile:
        def __init__(self, file):
            self.file = file
        def __getattr__(self, name):
            return getattr(self.file, name)
        def write(self, data):
            writes.append(data)
            assert contender.locked, "Contender wrote before acquiring real OS lock"
            return self.file.write(data)
    monkeypatch.setattr(runtime.os, "fstat", stale_size)
    monkeypatch.setattr(runtime.os, "fdopen", lambda *a, **kw: ObservedFile(original_fdopen(*a, **kw)))
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(contender.acquire(), 0.08)
        assert writes == [] and contender.file is None and not contender.locked
        assert owner.locked
    finally:
        owner.release()
    # Once the actual owner releases, ownership is granted before initialization.
    await contender.acquire()
    try:
        assert contender.locked and writes == [b"\0"]
    finally:
        contender.release()
    assert path.read_bytes() == b"\0" and contender.file is None


async def test_same_data_directory_lease_is_held_until_close(rig, monkeypatch):
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", ready)
    await rig.owner.start()
    other = runtime.ManagedStandalone(rig.config, rig.owner.cache_dir, rig.owner.data_dir)
    other.config.oblp_standalone_startup_timeout = 0.1
    with pytest.raises(asyncio.TimeoutError):
        await other.start()
    assert len(rig.owners) == 1 and other._lease.file is None
    await rig.owner.close()
    fresh = runtime.ManagedStandalone(rig.config, rig.owner.cache_dir, rig.owner.data_dir)
    await fresh.start()
    await fresh.close()


@pytest.mark.parametrize("existing", ["unknown-extension", "wrong-marker", "unmarked-data"])
async def test_refuse_unsafe_data_before_download(rig, existing):
    data = rig.owner.data_dir / "data"
    data.mkdir(parents=True)
    if existing == "wrong-marker":
        (rig.owner.data_dir / ".managed-version").write_text("5.5.15")
    elif existing == "unmarked-data":
        (data / "database.h2").write_bytes(b"old")
    else:
        (rig.owner.data_dir / ".managed-version").write_text("5.5.93")
        extensions = data / "extensions"
        extensions.mkdir()
        (extensions / "unexpected.jar").write_bytes(b"unknown")
    with pytest.raises(runtime.ManagedStandaloneError):
        await rig.owner.start()
    assert not rig.calls and rig.owner._lease.file is None


@pytest.mark.parametrize("bad", ["good", "malformed", "mismatch", "foreign-key", "false", "exit"])
async def test_real_local_health_validation_cleanup(rig, monkeypatch, bad):
    runners = []
    original = runtime.ManagedStandalone._wait_ready
    async def local_health(self, version):
        async def rest(request):
            if request.headers.get("Authorization") != "Bearer " + self._rest_key or bad == "foreign-key":
                return web.Response(status=401)
            if bad == "malformed":
                return web.json_response({"healthy": "yes", "details": {}})
            return web.json_response({"healthy": bad != "false", "details": {}})
        async def bridge(request):
            assert request.headers["Authorization"] == "Bearer " + self._bridge_key
            return web.json_response({"healthy": True, "version": "2", "mode": "trust_realtime", "luckPermsVersion": "5.5.15" if bad == "mismatch" else version, "profile": "lp-" + version})
        for name, handler in (("_rest_url", rest), ("_bridge_url", bridge)):
            app = web.Application()
            app.router.add_get("/health", handler)
            runner = web.AppRunner(app)
            await runner.setup()
            runners.append(runner)
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            setattr(self, name, "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1]))
        if bad == "exit":
            self._process.alive = False
        await original(self, version)
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", local_health)
    rig.owner.config.oblp_standalone_startup_timeout = 0.2
    try:
        if bad == "good":
            await rig.owner.start()
            assert rig.owner.state == "ready"
            await rig.owner.close()
        else:
            with pytest.raises((runtime.ManagedStandaloneError, asyncio.TimeoutError)):
                await rig.owner.start()
        assert not rig.owners[0].alive and rig.owner._lease.file is None
    finally:
        for runner in runners:
            await runner.cleanup()


@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_provision_failure_can_retry_same_version_directory(rig, monkeypatch, failure):
    original = runtime.ensure_cached_artifact
    entered = asyncio.Event()
    async def interrupted(pin, cache, **kwargs):
        entered.set()
        if failure == "error":
            raise OSError("synthetic download failure")
        await asyncio.Event().wait()
    monkeypatch.setattr(runtime, "ensure_cached_artifact", interrupted)
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", ready)
    task = asyncio.create_task(rig.owner.start())
    await entered.wait()
    assert (rig.owner.data_dir / ".managed-version").read_text("ascii") == "5.5.93"
    assert (rig.owner.data_dir / "data/extensions").is_dir()
    with pytest.raises(runtime.ManagedStandaloneError):
        _ = rig.owner.rest_url
    if failure == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(OSError, match="synthetic download failure"):
            await task
    assert rig.owner._lease.file is None and not rig.owners
    monkeypatch.setattr(runtime, "ensure_cached_artifact", original)
    retry = runtime.ManagedStandalone(rig.config, rig.owner.cache_dir, rig.owner.data_dir)
    await retry.start()
    assert retry.state == "ready" and len(rig.owners) == 1
    await retry.close()


async def test_pending_spawn_retains_lease_until_confirmed_closed(rig, monkeypatch):
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", ready)
    await rig.owner.start()
    child = rig.owners[0]
    confirmed = asyncio.Event()
    child.alive = False  # No adopted handle yet does NOT prove closed.
    child.state = "stopping"
    async def pending_close(timeout):
        raise runtime.ManagedStandaloneError("pending spawn")
    async def wait_closed():
        await confirmed.wait()
        child.state = "closed"
    child.close = pending_close
    child.wait_closed = wait_closed
    with pytest.raises(runtime.ManagedStandaloneError):
        await rig.owner.close()
    assert rig.owner.state != "closed" and rig.owner._lease.locked
    other = runtime.ManagedStandalone(rig.config, rig.owner.cache_dir, rig.owner.data_dir)
    other.config.oblp_standalone_startup_timeout = 0.05
    with pytest.raises(asyncio.TimeoutError):
        await other.start()
    assert len(rig.owners) == 1
    confirmed.set()
    await rig.owner._lease_observer
    assert rig.owner._lease.file is None
    assert rig.owner.state != "closed"  # Observer does not claim foreground success.


async def test_close_is_bounded_when_start_resists_cancellation(rig, monkeypatch):
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = runtime.ensure_cached_artifact
    async def stubborn(pin, cache, **kwargs):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        return await original(pin, cache)
    monkeypatch.setattr(runtime, "ensure_cached_artifact", stubborn)
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", ready)
    rig.owner.config.oblp_standalone_shutdown_timeout = 0.05
    task = asyncio.create_task(rig.owner.start())
    await entered.wait()
    try:
        with pytest.raises(runtime.ManagedStandaloneError, match="startup cleanup"):
            await asyncio.wait_for(rig.owner.close(), 0.3)
        await cancelled.wait()
        assert not task.done() and rig.owner._lease.locked
        with pytest.raises(runtime.ManagedStandaloneError):
            _ = rig.owner.rest_url
    finally:
        release.set()
        with pytest.raises(runtime.ManagedStandaloneError, match="close was requested"):
            await task
        await rig.owner._startup_observer
    assert rig.owner._lease.file is None and not rig.owners[0].alive


async def test_download_budget_is_not_startup_budget(rig, monkeypatch):
    original = runtime.ensure_cached_artifact
    async def slow(pin, cache, **kwargs):
        await asyncio.sleep(0.08)
        return await original(pin, cache)
    rig.owner.config.oblp_standalone_startup_timeout = 0.05
    monkeypatch.setattr(runtime, "ensure_cached_artifact", slow)
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", ready)
    await rig.owner.start()
    await rig.owner.close()


async def test_close_during_start_cancels_and_releases(rig, monkeypatch):
    entered = asyncio.Event()
    async def blocked(self, version):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", blocked)
    task = asyncio.create_task(rig.owner.start())
    await entered.wait()
    await rig.owner.close()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rig.owner.state == "closed" and not rig.owners[0].alive
    assert rig.owner._lease.file is None


async def test_failure_cleanup_does_not_replace_original(rig, monkeypatch):
    async def broken(self, version):
        raise ValueError("original health error")
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", broken)
    original = runtime.ManagedJavaProcess.close
    async def cleanup_error(self, timeout):
        await original(self, timeout)
        raise RuntimeError("cleanup error")
    monkeypatch.setattr(runtime.ManagedJavaProcess, "close", cleanup_error)
    with pytest.raises(ValueError, match="original health error"):
        await rig.owner.start()
    assert rig.owner._lease.file is None


def test_release_asset_metadata_binds_exact_file_digest_and_size():
    raw = jar_bytes()
    filename = "editor-bridge-lp-5.5.93.jar"
    digest = hashlib.sha256(raw).hexdigest()
    asset = {"name": filename, "state": "uploaded", "id": 1, "size": len(raw),
             "digest": "sha256:" + digest,
             "url": loader._API + "/releases/assets/1",
             "browser_download_url": "https://github.com/" + loader._REPO + "/releases/download/v0.2.0/" + filename}
    release = {"tag_name": "v0.2.0", "draft": False, "prerelease": False, "assets": [asset]}
    assert loader._asset(json.dumps(release).encode(), "v0.2.0", filename)[:2] == (digest, len(raw))
    with pytest.raises(loader.BridgeResourceError):
        loader._asset(json.dumps(release).encode(), "v0.2.0", "editor-bridge-lp-5.5.15.jar")
    asset["digest"] = None
    with pytest.raises(loader.BridgeResourceError):
        loader._asset(json.dumps(release).encode(), "v0.2.0", filename)


def test_embedded_bridge_reader_is_not_a_runtime_fallback():
    assert not hasattr(loader, "load_bridge_resource")
    assert callable(loader.ensure_bridge_resource)


@pytest.mark.parametrize("extra", ["net/luckperms/api/LuckPerms.class", "me/lucko/luckperms/Main.class", "luckperms-standalone.jarinjar", "../escape", "nested.jar"])
def test_bridge_cannot_bundle_engine_or_unsafe_entries(extra):
    with pytest.raises(loader.BridgeResourceError):
        loader._validate_jar(jar_bytes(extra))


async def test_download_credentials_are_not_inherited_by_java(rig, health_http, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "fixture-download-token")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-other-token")
    await rig.owner.start()
    rig.java.assert_awaited_once_with(rig.config.oblp_java_command)
    assert "GH_TOKEN" not in rig.owners[0].env and "GITHUB_TOKEN" not in rig.owners[0].env
    await rig.owner.close()

def test_ready_instance_prints_its_endpoint_and_ephemeral_keys(monkeypatch):
    """Whoever runs this owns the loopback instance, so the address and the
    per-process key are printed rather than hidden: they die with the run."""
    messages = []

    class _Logger:
        def info(self, text, *args):
            messages.append(text)

    monkeypatch.setattr(runtime, "logger", _Logger())
    service = runtime.ManagedStandalone.__new__(runtime.ManagedStandalone)
    service._rest_url = "http://127.0.0.1:19001"
    service._bridge_url = "http://127.0.0.1:19002"
    service._rest_key = "rest-key-fixture"
    service._bridge_key = "bridge-key-fixture"
    service.bridge_installed = True
    service._announce_endpoint()
    printed = "\n".join(messages)
    assert "19001" in printed and "rest-key-fixture" in printed
    assert "19002" in printed and "bridge-key-fixture" in printed
    # The text must say why this is safe to print, or someone will treat it as a leak.
    assert "仅本进程有效" in printed and "127.0.0.1" in printed


def test_missing_extension_does_not_advertise_a_bridge_key(monkeypatch):
    messages = []

    class _Logger:
        def info(self, text, *args):
            messages.append(text)

    monkeypatch.setattr(runtime, "logger", _Logger())
    service = runtime.ManagedStandalone.__new__(runtime.ManagedStandalone)
    service._rest_url = "http://127.0.0.1:19001"
    service._bridge_url = "http://127.0.0.1:19002"
    service._rest_key = "rest-key-fixture"
    service._bridge_key = "bridge-key-fixture"
    service.bridge_installed = False
    service._announce_endpoint()
    printed = "\n".join(messages)
    assert "rest-key-fixture" in printed
    assert "bridge-key-fixture" not in printed
    assert "未安装编辑扩展" in printed
