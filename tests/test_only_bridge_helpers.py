"""Offline fake ZIP fixtures: no JVM/build/network or published Release claim."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    obj = importlib.util.module_from_spec(spec)
    sys.modules[name] = obj
    spec.loader.exec_module(obj)
    return obj


bridge = load("test_bridge_helpers", "test-only-bridge.py")
prepare = load("test_bridge_prepare", "prepare-test-bridges.py")


def fake_jar():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as jar:
        jar.writestr("extension.json", '{"class":"org.oblp.editorbridge.EditorBridgeExtension"}')
        for name in ("EditorBridgeExtension", "LpProfile", "BridgeServer"):
            jar.writestr("org/oblp/editorbridge/" + name + ".class", b"\xca\xfe\xba\xbe\x00\x00\x00\x41")
    return out.getvalue()


def receipt(directory):
    directory.mkdir(parents=True, exist_ok=True)
    profiles = {}
    for version in bridge.VERSIONS:
        raw = fake_jar()
        filename = "editor-bridge-lp-" + version + ".jar"
        (directory / filename).write_bytes(raw)
        profiles[version] = dict(file=filename, sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
    path = directory / "bridge-build.json"
    path.write_text(json.dumps(dict(schema=1, source_sha="a" * 40, source_sha256=bridge.source_sha256(), profiles=profiles)))
    return path


def mark(directory, monkeypatch):
    directory.mkdir(parents=True, exist_ok=True)
    token = "b" * 32
    (directory / ".managed-test-owner").write_text(token)
    monkeypatch.chdir(directory)
    return dict(OBLP_MANAGED_WORKER_ROOT=str(directory), OBLP_MANAGED_WORKER_TOKEN=token)


def test_import_does_not_bootstrap_or_call_production_loader(tmp_path):
    code = "import runpy,sys;runpy.run_path(sys.argv[1]);assert 'nonebot' not in sys.modules"
    assert subprocess.run([sys.executable, "-c", code, str(ROOT / "scripts/test-only-bridge.py")], cwd=tmp_path).returncode == 0


@pytest.mark.parametrize("fault", ["one_profile", "extra_profile", "filename", "size", "hash", "source", "unknown_key", "duplicate", "invalid_jar"])
def test_exact_receipt_rejects_tamper_before_override(tmp_path, fault):
    path = receipt(tmp_path)
    obj = json.loads(path.read_text())
    item = obj["profiles"]["5.5.93"]
    if fault == "one_profile": del obj["profiles"]["5.5.15"]
    elif fault == "extra_profile": obj["profiles"]["5.5.94"] = item
    elif fault == "filename": item["file"] = "../untrusted.jar"
    elif fault == "size": item["size"] += 1
    elif fault == "hash": item["sha256"] = "0" * 64
    elif fault == "source": obj["source_sha256"] = "0" * 64
    elif fault == "unknown_key": obj["auto_execute"] = True
    elif fault == "invalid_jar":
        raw = b"not a bridge"
        (tmp_path / item["file"]).write_bytes(raw)
        item.update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    path.write_text(json.dumps(obj) if fault != "duplicate" else '{"schema":1,"schema":1}')
    with pytest.raises((ValueError, RuntimeError)):
        bridge.validate_build(path)


def test_parent_manifest_bytes_and_source_are_independent_checks(tmp_path):
    path = receipt(tmp_path)
    obj, sha = bridge.validate_build(path)
    with pytest.raises(ValueError, match="manifest changed"):
        bridge.validate_build(path, manifest_sha="0" * 64)
    with pytest.raises(ValueError, match="fingerprint"):
        bridge.validate_build(path, manifest_sha=sha, source_sha="0" * 64)
    assert obj["source_sha"] == "a" * 40
    del obj["source_sha"]
    path.write_text(json.dumps(obj))
    bridge.validate_build(path)  # Commit optional locally; official publish verifier requires it.


def test_forwarding_requires_current_parent_marker_but_never_reads_assets(tmp_path, monkeypatch):
    env = dict(zip(bridge.ENV_KEYS, ("missing-assets", "c" * 64, "d" * 64)))
    with pytest.raises(ValueError, match="marked parent"):
        bridge.forwarded_environment(env)
    env.update(mark(tmp_path / "managed-parent", monkeypatch))
    monkeypatch.setattr(bridge, "validate_build", lambda *a, **k: pytest.fail("unknown forwarding read assets"))
    assert bridge.forwarded_environment(env) == {key: env[key] for key in bridge.ENV_KEYS}
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="current private parent"):
        bridge.forwarded_environment(env)


async def test_async_exact_version_loader_restores_on_exception(tmp_path, monkeypatch):
    from nonebot_plugin_onebot_luckperms.standalone import runtime
    env = bridge.environment(receipt(tmp_path / "assets"))
    env.update(mark(tmp_path / "managed-worker", monkeypatch))
    import aiohttp
    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: pytest.fail("local bridge opened network session"))
    original = runtime.ensure_bridge_resource
    with pytest.raises(RuntimeError, match="fake startup failure"):
        with bridge.activate("5.5.93", env) as local:
            assert runtime.ensure_bridge_resource is not original
            import inspect
            from nonebot_plugin_onebot_luckperms.standalone.loader import LocalBridge
            assert "timeout" not in inspect.signature(runtime.ensure_bridge_resource).parameters
            with pytest.raises(ValueError, match="receipt"):
                await runtime.ensure_bridge_resource("5.5.93", tmp_path / "cache",
                    local=LocalBridge(local.path, "0" * 64, local.size))
            resource = await runtime.ensure_bridge_resource("5.5.93", tmp_path / "cache")
            assert resource.sha256 == local.sha256 and resource.content == local.path.read_bytes()
            assert resource.filename == "editor-bridge-lp-5.5.93.jar"
            with pytest.raises(ValueError, match="exact reviewed"):
                await runtime.ensure_bridge_resource("5.5.15", tmp_path / "cache")
            raise RuntimeError("fake startup failure")
    assert runtime.ensure_bridge_resource is original


async def test_changed_bytes_rejected_by_original_loader_after_activation(tmp_path, monkeypatch):
    from nonebot_plugin_onebot_luckperms.standalone import runtime, loader
    path = receipt(tmp_path / "assets")
    env = bridge.environment(path)
    env.update(mark(tmp_path / "managed-worker", monkeypatch))
    original_loader = runtime.ensure_bridge_resource
    with bridge.activate("5.5.93", env) as local:
        local.path.write_bytes(b"replacement untrusted JAR")
        with pytest.raises(loader.BridgeResourceError):
            await runtime.ensure_bridge_resource("5.5.93", tmp_path / "cache")
    assert runtime.ensure_bridge_resource is original_loader


def test_no_unmarked_activation_or_unknown_asset_io(tmp_path, monkeypatch):
    env = bridge.environment(receipt(tmp_path))
    with pytest.raises(ValueError, match="marked private worker"):
        with bridge.activate("5.5.93", env):
            pytest.fail("unmarked asset executed")
    monkeypatch.setattr(bridge, "validate_build", lambda *a, **k: pytest.fail("unknown read assets"))
    with pytest.raises(ValueError, match="Unsupported"):
        with bridge.activate("5.5.94", env):
            pytest.fail("unknown override")


def test_prepare_fresh_two_builds_and_manifest_last(tmp_path, monkeypatch):
    c = load("test_prepare_compat", "ci-compatibility.py")
    calls = []
    monkeypatch.setattr(prepare, "module", lambda name, filename: bridge if filename == "test-only-bridge.py" else c)
    def official(version, cache):
        calls.append(("prepare", version))
        return tmp_path, {}
    def build(version, prepared, output):
        calls.append(("build", version))
        raw = fake_jar()
        (output / ("editor-bridge-1.0.0-lp-" + version + ".jar")).write_bytes(raw)
        return dict(sha256=hashlib.sha256(raw).hexdigest())
    monkeypatch.setattr(c, "prepare", official)
    monkeypatch.setattr(c, "build", build)
    monkeypatch.setattr(c, "suite_summary", lambda output: calls.append(("checked", output.name)))
    output = tmp_path / "release-assets"
    assert prepare.main(["--output", str(output), "--source-sha", "a" * 40]) == 0
    assert calls == [("prepare", "5.5.15"), ("build", "5.5.15"), ("checked", "lp-5.5.15"),
                     ("prepare", "5.5.93"), ("build", "5.5.93"), ("checked", "lp-5.5.93")]
    assert set(p.name for p in output.iterdir()) == {"bridge-build.json", "editor-bridge-lp-5.5.15.jar", "editor-bridge-lp-5.5.93.jar"}
    bridge.validate_build(output / "bridge-build.json")


def test_prepare_compile_failure_never_publish_receipt(tmp_path, monkeypatch):
    c = load("test_prepare_failed_compat", "ci-compatibility.py")
    monkeypatch.setattr(prepare, "module", lambda name, filename: bridge if filename == "test-only-bridge.py" else c)
    monkeypatch.setattr(c, "prepare", lambda *a: (tmp_path, {}))
    monkeypatch.setattr(c, "build", lambda *a: (_ for _ in ()).throw(RuntimeError("compile failed")))
    output = tmp_path / "release-assets"
    with pytest.raises(RuntimeError, match="compile failed"):
        prepare.main(["--output", str(output)])
    assert not output.exists()


def test_output_cannot_write_package_even_with_explicit_cli():
    with pytest.raises(ValueError, match="outside the package"):
        prepare.main(["--output", str(ROOT / "nonebot_plugin_onebot_luckperms/standalone/resources")])


@pytest.mark.parametrize("malformed_while_active", [False, True])
def test_worker_audit_is_inert_after_return_and_never_throws_parser_errors(tmp_path, monkeypatch, malformed_while_active):
    managed = load("test_bridge_audit_worker", "test-managed.py")
    directory = tmp_path / "managed-unknown-audit"
    directory.mkdir()
    monkeypatch.chdir(directory)
    monkeypatch.setenv("OBLP_MANAGED_INTEGRATION_ALLOW_WRITES", "1")
    monkeypatch.setenv("OBLP_MANAGED_WORKER_ROOT", str(directory))
    monkeypatch.setenv("OBLP_MANAGED_WORKER_TOKEN", "a" * 32)
    (directory / ".managed-test-owner").write_text("a" * 32)
    monkeypatch.setattr(managed, "bootstrap", lambda directory: object())
    captured = []
    # Deliberately malformed Windows quote sequence: observation must not raise.
    malformed = '"C:\\Program Files\\Python\\python.exe" -c "unterminated'
    async def unknown(root, directory, report, spawns):
        captured.append(spawns)
        if malformed_while_active:
            sys.audit("subprocess.Popen", "python", malformed, None, None)
        report["unknown_version_before_download_java_directory_io"] = "PASS"
    monkeypatch.setattr(managed, "unknown_version", unknown)
    assert managed.worker("unknown") == (1 if malformed_while_active else 0)
    before = list(captured[0])
    sys.audit("subprocess.Popen", "python", malformed, None, None)
    sys.audit("subprocess.Popen", "python", ["python", "-c", "later fixture"], None, None)
    assert captured[0] == before


async def test_unknown_version_io_guard_disables_after_owned_close(tmp_path, monkeypatch):
    managed = load("test_bridge_unknown_audit_guard", "test-managed.py")
    from nonebot_plugin_onebot_luckperms.standalone import runtime
    observed = []
    class Owner:
        _process = None
        data_dir = tmp_path / "not-created-data"
        cache_dir = tmp_path / "not-created-cache"
        def __init__(self, *a, **k):
            pass
        async def start(self):
            with pytest.raises(AssertionError, match="process/network IO"):
                sys.audit("socket.connect", None, ("127.0.0.1", 1))
            raise ValueError("Unsupported LuckPerms version")
        async def close(self):
            observed.append("closed")
    monkeypatch.setattr(runtime, "ManagedStandalone", Owner)
    report = {}
    await managed.unknown_version(None, tmp_path, report, [])
    sys.audit("socket.connect", None, ("127.0.0.1", 1))
    assert observed == ["closed"] and report["unknown_version_before_download_java_directory_io"] == "PASS"


@pytest.mark.parametrize("missing", ["manifest", "one", "both"])
async def test_missing_inputs_use_original_loader_without_fabricating_receipt(tmp_path, monkeypatch, missing):
    from nonebot_plugin_onebot_luckperms.standalone import runtime
    path = receipt(tmp_path / "assets")
    obj = json.loads(path.read_text())
    if missing == "manifest":
        path.unlink()
    else:
        (path.parent / obj["profiles"]["5.5.93"]["file"]).unlink()
        if missing == "both":
            (path.parent / obj["profiles"]["5.5.15"]["file"]).unlink()
        with pytest.raises(ValueError, match="Missing bounded"):
            bridge.validate_build(path)  # strict preparation still requires all assets
    env = bridge.environment(path)
    env.update(mark(tmp_path / "managed-worker", monkeypatch))
    calls = []
    async def download(selected, cache, *, local=None):
        calls.append((selected, cache, local))
        raise RuntimeError("fake Release asset absent")
    monkeypatch.setattr(runtime, "ensure_bridge_resource", download)
    with bridge.activate("5.5.93", env) as local:
        with pytest.raises(RuntimeError, match="Release asset absent"):
            await runtime.ensure_bridge_resource("5.5.93", tmp_path / "cache")
    assert calls == [("5.5.93", tmp_path / "cache", local)]
    if missing == "manifest":
        assert local is None and not any(key in env for key in bridge.ENV_KEYS)
    else:
        assert not local.path.exists()
        assert (local.sha256, local.size) == (obj["profiles"]["5.5.93"]["sha256"], obj["profiles"]["5.5.93"]["size"])
    assert runtime.ensure_bridge_resource is download


@pytest.mark.parametrize("fault", ["hash", "directory", "metadata"])
def test_allow_missing_still_fails_present_invalid(tmp_path, fault):
    path = receipt(tmp_path)
    item = json.loads(path.read_text())["profiles"]["5.5.93"]
    if fault == "metadata":
        path.write_text("{}")
    else:
        asset = path.parent / item["file"]
        asset.unlink()
        asset.mkdir() if fault == "directory" else asset.write_bytes(b"wrong")
    with pytest.raises(ValueError):
        bridge.environment(path)
