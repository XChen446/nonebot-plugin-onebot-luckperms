"""Production lifecycle entrypoints, injected faults; no managed JVM/service."""
import asyncio
from unittest.mock import AsyncMock

import pytest

import nonebot_plugin_onebot_luckperms as root
from nonebot_plugin_onebot_luckperms.faults import Fault
from nonebot_plugin_onebot_luckperms.standalone import cache, download, loader, process, retry, runtime, versions
from tests.test_plugin_lifecycle import lifecycle
from tests.test_standalone_runtime import rig, health_http, ready
from tests.test_envsuperusers import backend
from tests.test_standalone_download import artifact, JAR
from tests.test_read_retry import Response, Session, Clock


class Hostile(RuntimeError):
    def __str__(self):
        raise AssertionError("exception string must never be inspected")
    def __repr__(self):
        raise AssertionError("exception repr must never be inspected")


async def test_root_stage_completed_and_secondary(lifecycle, caplog):
    primary = Hostile()
    lifecycle.load.side_effect = primary
    lifecycle.client.close.side_effect = OSError("Bearer private /user/path")
    with pytest.raises(Hostile) as caught:
        await root._init()
    assert caught.value is primary
    result = root.get_startup_result()
    assert result.fault == Fault("internal", "message_load", "lifecycle")
    assert result.completed_steps == ("initialize", "health", "initialize")
    assert result.outcome == "unknown" and result.write_attempted
    assert result.secondary == (Fault("filesystem", "cleanup", "lifecycle"),)
    assert caplog.text.count("phase=cleanup") == 1
    assert "resource=rest" in caplog.text and "private" not in caplog.text


async def test_root_before_bootstrap_not_unknown(lifecycle):
    lifecycle.client.health.side_effect = Hostile()
    with pytest.raises(Hostile):
        await root._init()
    assert root.get_startup_result().outcome == "not_started"
    assert not root.get_startup_result().write_attempted
    lifecycle.env.assert_not_called()


async def test_root_cancellation_has_no_failure_snapshot(lifecycle):
    lifecycle.client.start.side_effect = asyncio.CancelledError("private cancel")
    with pytest.raises(asyncio.CancelledError):
        await root._init()
    assert root.get_startup_result() is None


async def test_root_late_cleanup_error_visible_and_original_list_stable(lifecycle, monkeypatch, caplog):
    # The closer never completes, so the exact window does not change what is
    # asserted. Keep it wide enough that runner scheduling cannot exhaust it
    # before the cleanup loop reaches its deadline branch.
    monkeypatch.setattr(root, "_CLEANUP_TIMEOUT", 0.25)
    entered, release = asyncio.Event(), asyncio.Event()
    class Resource:
        async def close(self):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            raise Hostile()
    errors, cancellation = await root._close_resources(Resource())
    assert cancellation is None and len(errors) == 1 and isinstance(errors[0], TimeoutError)
    assert caplog.text.count("phase=cleanup") == 1 and "resource=observer" in caplog.text
    assert root._cleanup_tasks
    release.set()
    await asyncio.gather(*tuple(root._cleanup_tasks))
    await asyncio.sleep(0)
    assert len(errors) == 1 and not root._cleanup_tasks
    assert caplog.text.count("phase=cleanup") == 2 and "resource=editor" in caplog.text


async def test_bootstrap_primary_identity_steps_and_no_replay():
    from nonebot_plugin_onebot_luckperms.bootstrap import sync_envsuperusers
    client = backend()
    primary = Hostile()
    client.add_nodes.side_effect = primary
    with pytest.raises(Hostile) as caught:
        await sync_envsuperusers(client, {"42"})
    assert caught.value is primary
    result = primary.operation_result
    assert result.fault.phase == "add" and result.fault.source == "bootstrap"
    # The group permission was already correct, so only the leaver step precedes
    # the failing join write.
    assert result.completed_steps == ("remove",)
    assert result.write_attempted and result.outcome == "unknown"
    assert client.add_nodes.await_count == 1


@pytest.mark.parametrize("cancel", [False, True])
async def test_cache_unlink_cannot_replace_primary(monkeypatch, tmp_path, caplog, cancel):
    pin, *_ = artifact()
    primary = asyncio.CancelledError("private cancel") if cancel else Hostile()
    async def fail(*args, **kwargs):
        raise primary
    monkeypatch.setattr(cache, "download_artifact", fail)
    original = cache.Path.unlink
    def unlink(path, *args, **kwargs):
        if path.name.startswith(".attempt-"):
            raise OSError("private path")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(cache.Path, "unlink", unlink)
    with pytest.raises(type(primary)) as caught:
        await cache.ensure_cached_artifact(pin, tmp_path)
    assert caught.value is primary
    assert "phase=cleanup" in caplog.text and "private" not in caplog.text


async def test_cache_confirmed_publish_survives_unlink(monkeypatch, tmp_path, caplog):
    pin, *_ = artifact()
    async def valid(pin, path, **kwargs): path.write_bytes(JAR)
    monkeypatch.setattr(cache, "download_artifact", valid)
    monkeypatch.setattr(cache.Path, "unlink", lambda *a, **k: (_ for _ in ()).throw(OSError("private")))
    target = await cache.ensure_cached_artifact(pin, tmp_path)
    assert target.read_bytes() == JAR
    assert "resource=cache" in caplog.text


@pytest.mark.parametrize("status", [403, 429, 503])
async def test_loader_exhaustion_safe_fault_and_schedule(status):
    clock = Clock()
    budget = retry.ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rng=lambda: 0, rate_limit_delays=(20,40,60))
    operation = budget.operation()
    session = Session([Response(status=status) for _ in range(4)])
    with pytest.raises(retry.ReadRetryExhausted) as caught:
        await loader._response(session, loader._API + "/releases/tags/v0.2.2", operation, asset=False)
    assert caught.value.fault == Fault("http", "download", "artifact", status=status, attempts=4, requests=4)
    assert clock.sleeps == ([20,40,60] if status in (403,429) else [1,2,4])
    assert budget.deadline is None


async def test_download_transport_exhaustion_fault_counts():
    budget = retry.ReadRetryBudgetAsync(sleep=AsyncMock())
    session = Session([ConnectionResetError("private") for _ in range(4)])
    with pytest.raises(retry.ReadRetryExhausted) as caught:
        await download._bytes(session, "https://ghcr.io/token", budget=budget)
    assert caught.value.fault == Fault("transport", "download", "artifact", attempts=4, requests=4)
    assert len(session.calls) == 4


async def test_runtime_health_status_primary_survives_cleanup(rig, health_http, monkeypatch, caplog):
    health_http.replies["rest"] = [(500, b"Bearer private")]
    original = runtime.ManagedJavaProcess.close
    async def close(self, timeout):
        await original(self, timeout)
        raise Hostile()
    monkeypatch.setattr(runtime.ManagedJavaProcess, "close", close)
    with pytest.raises(runtime.ManagedStandaloneError) as caught:
        await rig.owner.start()
    assert caught.value.fault == Fault("http", "health", "rest", status=500)
    assert rig.owner.fault == caught.value.fault
    assert "spawn" in rig.owner.completed_steps
    assert rig.owner._lease.file is None
    assert "phase=cleanup" in caplog.text and "private" not in caplog.text


async def test_runtime_late_lease_observer_failure_visible(rig, monkeypatch, caplog):
    monkeypatch.setattr(runtime.ManagedStandalone, "_wait_ready", ready)
    await rig.owner.start()
    child = rig.owners[0]
    release = asyncio.Event()
    async def pending(timeout):
        child.state = "stopping"
        raise runtime.ManagedStandaloneError("pending")
    async def observed():
        await release.wait()
        raise Hostile()
    child.close, child.wait_closed = pending, observed
    with pytest.raises(runtime.ManagedStandaloneError): await rig.owner.close()
    assert rig.owner._lease.locked and rig.owner.state != "closed"
    release.set()
    with pytest.raises(Hostile): await rig.owner._lease_observer
    await asyncio.sleep(0)
    assert "resource=lease" in caplog.text
    # Settle only this fixture's owned fake process/lease.
    child.state = "closed"
    rig.owner._lease.release()


async def test_retry_child_cleanup_has_visible_safe_diagnostic(caplog):
    entered = asyncio.Event()
    async def action(op):
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            raise Hostile()
    task = asyncio.create_task(retry.ReadRetryBudgetAsync().run(action))
    await entered.wait()
    task.cancel("private")
    with pytest.raises(asyncio.CancelledError): await task
    assert "resource=observer" in caplog.text and "private" not in caplog.text


@pytest.mark.parametrize("cancel", [False, True])
async def test_download_unlink_all_attempted_preserves_primary(monkeypatch, tmp_path, caplog, cancel):
    pin, *_ = artifact()
    primary = asyncio.CancelledError("private") if cancel else Hostile()
    async def failure(*a, **k): raise primary
    monkeypatch.setattr(download, "_bytes", failure)
    seen = []
    def unlink(path, **kwargs):
        seen.append(path.name.split("-")[0])
        raise OSError("private")
    monkeypatch.setattr(download.Path, "unlink", unlink)
    with pytest.raises(type(primary)) as caught:
        await download.download_artifact(pin, tmp_path / "target")
    assert caught.value is primary
    assert seen == [".layer", ".jar"]
    assert caplog.text.count("phase=cleanup") >= 2 and "private" not in caplog.text


async def test_lock_release_secondary_preserves_primary(tmp_path, monkeypatch, caplog):
    lock = cache._ProcessLock(tmp_path / "owned.lock")
    await lock.__aenter__()
    primary = Hostile()
    wrapped = lock.file
    class File:
        closed = False
        def seek(self, *a): raise OSError("private unlock")
        def fileno(self): return wrapped.fileno()
        def close(self):
            wrapped.close()
            self.closed = True
    lock.file = File()
    if cache.os.name != "nt":
        import fcntl
        monkeypatch.setattr(fcntl, "flock", lambda *a: (_ for _ in ()).throw(OSError("private unlock")))
    await lock.__aexit__(type(primary), primary, None)
    assert lock.file is None and not lock.locked
    assert "resource=cache" in caplog.text and "private" not in caplog.text


async def test_atomic_write_primary_close_secondary(tmp_path, monkeypatch, caplog):
    original = runtime.os.fdopen
    primary = Hostile()
    class File:
        def __init__(self, file): self.file = file
        def write(self, raw): raise primary
        def close(self):
            self.file.close()
            raise OSError("private")
    monkeypatch.setattr(runtime.os, "fdopen", lambda *a: File(original(*a)))
    with pytest.raises(Hostile) as caught:
        runtime._atomic_write(tmp_path / "marker", b"data")
    assert caught.value is primary
    assert "resource=output" in caplog.text


async def test_process_late_retained_failure_visible(caplog):
    release = asyncio.Event()
    async def fail():
        await release.wait()
        raise Hostile()
    task = process._retain(fail(), phase="spawn")
    release.set()
    with pytest.raises(Hostile): await task
    await asyncio.sleep(0)
    assert task not in process._PENDING
    assert "phase=spawn" in caplog.text and "resource=process" in caplog.text


def test_script_fault_projection_strict_and_safe():
    from tests.test_managed_diagnostics import managed
    fault = {"category":"http", "phase":"health", "source":"rest", "status":500,
             "attempts":None, "requests":None}
    selected = managed.safe_diagnostic({"stdout":None, "stderr":None, "fault":fault})
    assert selected["fault"] == fault
    with pytest.raises(ValueError):
        managed.safe_diagnostic({"fault": {**fault, "message":"private"}})
    with pytest.raises(ValueError):
        managed.safe_diagnostic({"fault": {**fault, "source":"private"}})


@pytest.mark.parametrize("consumer", ["cache", "bridge_cache", "local"])
@pytest.mark.parametrize("failure", ["cancel", "read", "validate", "close"])
async def test_regular_read_close_secondary_keeps_original(monkeypatch, tmp_path, caplog, consumer, failure):
    from types import SimpleNamespace
    from tests.cancellation import observe_cancellation, assert_original_cancellation
    pin, *_ = artifact()
    path = tmp_path / "editor-bridge-lp-5.5.93.jar"
    path.write_bytes(JAR)
    opened = []
    entered = asyncio.Event()
    primary = Hostile()
    class File:
        def __init__(self):
            self.file = path.open("rb")
            opened.append(self)
        def fileno(self):
            if failure == "validate": raise primary
            return self.file.fileno()
        def read(self, size):
            if failure == "read": raise primary
            entered.set()
            return self.file.read(size)
        def close(self):
            self.file.close()
            raise OSError("private path Bearer secret close")
    monkeypatch.setattr(cache, "_regular_open", lambda *a, **k: File())
    async def run():
        if consumer == "cache": return await cache.verify_cached_artifact(path, pin)
        if consumer == "bridge_cache": return await loader._cached(path, pin.sha256, pin.size)
        return await loader._local_bytes(SimpleNamespace(path=path, sha256=pin.sha256, size=pin.size))
    if failure == "cancel":
        observed = []
        task = asyncio.create_task(observe_cancellation(run(), observed))
        await entered.wait()
        task.cancel("original read cancellation")
        with pytest.raises(asyncio.CancelledError) as caught: await task
        assert_original_cancellation(observed, caught.value, "original read cancellation")
    elif failure == "close":
        if consumer == "cache": assert await run() is False
        elif consumer == "bridge_cache": assert await run() is None
        else:
            with pytest.raises(OSError): await run()
    else:
        with pytest.raises(Hostile) as caught: await run()
        assert caught.value is primary
    assert opened and all(file.file.closed for file in opened)
    assert "phase=cleanup" in caplog.text and "resource=cache" in caplog.text
    assert "private" not in caplog.text and "secret" not in caplog.text




@pytest.mark.parametrize("local", [False, True])
async def test_loader_entry_cancel_close_never_selects_download(monkeypatch, tmp_path, local, caplog):
    from tests.test_bridge_release_download import transport, Response as ReleaseResponse, manifest, JAR as BRIDGE_JAR, SHA, FILENAME
    from tests.cancellation import observe_cancellation, assert_original_cancellation
    session, *_ = transport(monkeypatch, [ReleaseResponse(manifest())])
    monkeypatch.setattr(loader.metadata, "version", lambda name: "0.2.0")
    path = tmp_path / (FILENAME if local else SHA + ".jar")
    path.write_bytes(BRIDGE_JAR)
    entered = asyncio.Event()
    class File:
        def __init__(self): self.file = path.open("rb")
        def fileno(self): return self.file.fileno()
        def read(self, size):
            entered.set()
            return self.file.read(size)
        def close(self):
            self.file.close()
            raise OSError("private close")
    monkeypatch.setattr(cache, "_regular_open", lambda *a, **k: File())
    # Hold the actual read's cooperative yield until cancellation reaches the
    # budget-owned child; do not race a one-chunk EOF against parent draining.
    original_sleep = asyncio.sleep
    async def read_barrier(delay):
        if entered.is_set():
            await asyncio.Event().wait()
        else:
            await original_sleep(delay)
    monkeypatch.setattr(loader.asyncio, "sleep", read_barrier)
    descriptor = loader.LocalBridge(path, SHA, len(BRIDGE_JAR)) if local else None
    observed = []
    task = asyncio.create_task(observe_cancellation(loader.ensure_bridge_resource("5.5.93", tmp_path, local=descriptor), observed))
    await entered.wait()
    task.cancel("original loader cancellation")
    with pytest.raises(asyncio.CancelledError) as caught: await task
    assert_original_cancellation(observed, caught.value, "original loader cancellation")
    assert len(session.calls) == (0 if local else 1)
    assert not list(tmp_path.glob(".bridge-*"))
    assert "private" not in caplog.text


async def test_cache_entry_cancel_close_never_downloads(monkeypatch, tmp_path):
    pin, *_ = artifact()
    path = tmp_path / (pin.sha256 + ".jar")
    path.write_bytes(JAR)
    entered = asyncio.Event()
    class File:
        def __init__(self): self.file = path.open("rb")
        def fileno(self): return self.file.fileno()
        def read(self, size):
            entered.set()
            return self.file.read(size)
        def close(self):
            self.file.close()
            raise OSError("private")
    monkeypatch.setattr(cache, "_regular_open", lambda *a, **k: File())
    downloader = AsyncMock()
    monkeypatch.setattr(cache, "download_artifact", downloader)
    task = asyncio.create_task(cache.ensure_cached_artifact(pin, tmp_path))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    downloader.assert_not_called()
    assert path.read_bytes() == JAR


class _BridgePhaseDone(Exception):
    """Sentinel: stop startup right after the bridge phase."""


@pytest.mark.parametrize("kind", ["filesystem", "transport", "source", "configuration"])
async def test_loader_entry_fault_degrades_without_blocking_root(monkeypatch, tmp_path, lifecycle, kind, caplog):
    import aiohttp
    faults = {"filesystem": Fault("filesystem", "cache", "artifact"),
              "transport": Fault("transport", "download", "artifact"),
              "source": Fault("protocol", "validate", "artifact"),
              "configuration": Fault("configuration", "validate", "artifact")}
    expected = faults[kind]
    error = {"filesystem": OSError("private path"), "transport": aiohttp.ClientError("Bearer secret"),
             "source": download.ArtifactError("safe", fault=expected), "configuration": ValueError("private config")}[kind]
    action = AsyncMock(side_effect=error)
    monkeypatch.setattr(loader, "_ensure", action)
    owner = runtime.ManagedStandalone(root.plugin_config, cache_dir=tmp_path / "cache", data_dir=tmp_path / "data")
    # The editor bridge is one capability area, so its failure must not take the
    # backend down with it: the fault is recorded and provisioning carries on.
    # Stop at the next phase so this asserts the degradation contract only.
    async def stop_at_java_probe(*args, **kwargs):
        raise _BridgePhaseDone
    monkeypatch.setattr(runtime, "check_java_version", stop_at_java_probe)
    with pytest.raises(_BridgePhaseDone):
        await owner._start(runtime.resolve_version("5.5.93"))
    assert owner.bridge_fault == expected
    assert owner.bridge_degraded is False
    assert action.await_count == 1
    assert "private" not in caplog.text and "secret" not in caplog.text


@pytest.mark.parametrize("endpoint,expected", [("rest", "backend_auth"), ("bridge", "http")])
@pytest.mark.parametrize("status", [401, 403])
async def test_health_auth_classification_root_propagation(rig, health_http, lifecycle, endpoint, expected, status, caplog):
    health_http.replies[endpoint] = [(status, b"Bearer secret untrusted")]
    lifecycle.service_factory.return_value = rig.owner
    with pytest.raises(runtime.ManagedStandaloneError) as caught: await root._init()
    category = "backend_auth" if status == 401 else expected
    fault = Fault(category, "health", endpoint, status=status)
    assert caught.value.fault == rig.owner.fault == root.get_startup_result().fault == fault
    assert health_http.requests.count(endpoint) == 1
    assert "category=" + category in caplog.text and "secret" not in caplog.text


@pytest.mark.parametrize("case,category,phase", [("version", "compatibility", "validate"),
    ("descriptor", "arguments", "validate"), ("credential", "configuration", "validate"),
    ("metadata", "protocol", "validate"), ("output", "filesystem", "download")])
async def test_loader_actual_policy_and_filesystem_sites(monkeypatch, tmp_path, case, category, phase):
    from tests.test_bridge_release_download import transport, Response as ReleaseResponse, manifest, FILENAME
    responses = [ReleaseResponse(manifest())]
    if case == "metadata": responses = [ReleaseResponse(b"invalid metadata")]
    if case == "output":
        from tests.test_bridge_release_download import JAR as BRIDGE_JAR
        responses.append(ReleaseResponse(BRIDGE_JAR))
    session, *_ = transport(monkeypatch, responses)
    monkeypatch.setattr(loader.metadata, "version", lambda name: "0.2.0")
    kwargs = {}
    if case == "descriptor": kwargs["local"] = object()
    if case == "credential": monkeypatch.setenv("GH_TOKEN", "secret value with spaces")
    if case == "output":
        original = loader.os.fdopen
        class Output:
            def __init__(self, fd, mode): self.file = original(fd, mode)
            def __getattr__(self, name): return getattr(self.file, name)
            def write(self, raw): raise OSError("private output")
        monkeypatch.setattr(loader.os, "fdopen", lambda fd, mode, **kw: Output(fd, mode) if mode == "w+b" else original(fd, mode, **kw))
    with pytest.raises(loader.BridgeResourceError) as caught:
        await loader.ensure_bridge_resource("unsupported" if case == "version" else "5.5.93", tmp_path, **kwargs)
    assert caught.value.fault == Fault(category, phase, "artifact")
    assert "secret" not in str(caught.value) and "private" not in str(caught.value)
    assert len(session.calls) == (2 if case == "output" else 1 if case == "metadata" else 0)


async def test_publish_validation_error_and_close_keep_primary(monkeypatch, tmp_path, caplog):
    pin, *_ = artifact()
    primary = Hostile()
    async def downloaded(pin, path, **kwargs): path.write_bytes(JAR)
    monkeypatch.setattr(cache, "download_artifact", downloaded)
    monkeypatch.setattr(cache, "verify_cached_artifact", AsyncMock(side_effect=[False, True]))
    class File:
        def __init__(self, path): self.file = path.open("rb")
        def fileno(self): raise primary
        def close(self):
            self.file.close()
            raise OSError("private close")
    monkeypatch.setattr(cache, "_regular_open", lambda path, **kw: File(path))
    with pytest.raises(Hostile) as caught: await cache.ensure_cached_artifact(pin, tmp_path)
    assert caught.value is primary
    assert not (tmp_path / (pin.sha256 + ".jar")).exists()
    assert "phase=cleanup" in caplog.text and "private" not in caplog.text
