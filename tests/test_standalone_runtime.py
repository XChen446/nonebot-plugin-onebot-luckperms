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
    monkeypatch.setattr(runtime, "load_bridge_resource", lambda version: bridge)
    java = AsyncMock(return_value=21)
    monkeypatch.setattr(runtime, "check_java_version", java)

    async def download(pin, cache, *, timeout):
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

    Regression source: parent-reported real fresh OwnedJVM matrix diagnosis,
    authenticated REST GET /health returned 404 during route initialization.
    The response sequence below makes that startup window deterministic.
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
    await rig.owner.close()


@pytest.mark.parametrize("endpoint", ["rest", "bridge"])
@pytest.mark.parametrize("status", [401, 403, 301, 302, 307, 400, 405, 418, 500, 502, 504, 599])
async def test_non_transient_status_fails_without_retry(rig, health_http, endpoint, status):
    health_http.replies[endpoint] = [(status, b"untrusted response")]
    with pytest.raises(runtime.ManagedStandaloneError, match="authentication/status"):
        await rig.owner.start()
    assert health_http.requests.count(endpoint) == 1
    assert rig.owner.state == "failed"
    assert rig.owners[0].state == "closed" and rig.owner._lease.file is None


@pytest.mark.parametrize("body", [b"not json", [], {"healthy": "yes", "details": {}},
                                  {"healthy": True, "details": []}])
async def test_malformed_rest_is_not_masked_by_bridge_not_ready(rig, health_http, body):
    health_http.replies["rest"] = [(200, body)]
    health_http.replies["bridge"] = [(503, b"initializing")]
    with pytest.raises(runtime.ManagedStandaloneError, match="Malformed"):
        await rig.owner.start()
    assert health_http.requests == ["rest"]
    assert rig.owners[0].state == "closed" and rig.owner._lease.file is None


@pytest.mark.parametrize("changes", [{"healthy": "yes"}, {"version": "3"},
                                    {"mode": "other"}, {"luckPermsVersion": "5.5.15"},
                                    {"profile": "lp-5.5.15"}, {"profile": None}])
async def test_bridge_profile_malformed_fails_without_retry(rig, health_http, changes):
    health_http.replies["bridge"] = [(200, {**health_http.bridge, **changes})]
    with pytest.raises(runtime.ManagedStandaloneError, match="version/profile mismatch"):
        await rig.owner.start()
    assert health_http.requests == ["rest", "bridge"]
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
    assert health_http.requests == ["rest"]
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
    rig.owner.config.oblp_standalone_version = "latest"
    with pytest.raises(ValueError):
        await rig.owner.start()
    assert not rig.owner.data_dir.exists() and not rig.java.called and not rig.calls


async def test_missing_bridge_before_java_download(rig, monkeypatch):
    monkeypatch.setattr(runtime, "load_bridge_resource", lambda v: (_ for _ in ()).throw(loader.BridgeResourceError("missing")))
    with pytest.raises(loader.BridgeResourceError):
        await rig.owner.start()
    assert not rig.java.called and not rig.calls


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
    async def interrupted(pin, cache, *, timeout):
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
    async def stubborn(pin, cache, *, timeout):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        return await original(pin, cache, timeout=timeout)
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
    async def slow(pin, cache, *, timeout):
        await asyncio.sleep(0.08)
        return await original(pin, cache, timeout=timeout)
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


def test_resource_manifest_and_zip_integrity(tmp_path, monkeypatch):
    resources = tmp_path / "resources"
    resources.mkdir()
    raw = jar_bytes()
    filename = "editor-bridge-lp-5.5.93.jar"
    target = resources / filename
    target.write_bytes(raw)
    manifest = resources / "bridges.json"
    manifest.write_text(json.dumps({"schema": 1, "profiles": {"5.5.93": {"file": filename, "sha256": hashlib.sha256(raw).hexdigest()}}}))
    monkeypatch.setattr(loader.resources, "files", lambda package: tmp_path)
    assert loader.load_bridge_resource("5.5.93").content == raw
    target.write_bytes(raw + b"corruption")
    with pytest.raises(loader.BridgeResourceError):
        loader.load_bridge_resource("5.5.93")
    with pytest.raises(loader.BridgeResourceError):
        loader.load_bridge_resource("5.5.15")


def test_actual_packaged_bridges_pass_integrity():
    for version in ("5.5.15", "5.5.93"):
        bridge = loader.load_bridge_resource(version)
        assert hashlib.sha256(bridge.content).hexdigest() == bridge.sha256


@pytest.mark.parametrize("extra", ["net/luckperms/api/LuckPerms.class", "me/lucko/luckperms/Main.class", "luckperms-standalone.jarinjar", "../escape", "nested.jar"])
def test_bridge_cannot_bundle_engine_or_unsafe_entries(extra):
    with pytest.raises(loader.BridgeResourceError):
        loader._validate_jar(jar_bytes(extra))
