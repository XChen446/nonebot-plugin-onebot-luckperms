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


def test_ctor_has_no_io_or_secrets(rig):
    assert not rig.owner.data_dir.exists()
    assert not rig.owner.cache_dir.exists()
    assert not rig.calls and not rig.owners and not rig.java.called
    assert rig.owner._rest_key is None
    for name in ("rest_url", "rest_api_key", "bridge_url", "bridge_key"):
        with pytest.raises(runtime.ManagedStandaloneError):
            getattr(rig.owner, name)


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
