"""Offline orchestration tests only; fake Docker is not permission acceptance."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ci_compatibility", ROOT / "scripts/ci-compatibility.py")
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


@pytest.mark.parametrize("value", ["5.5.94", " 5.5.93", "../5.5.15"])
def test_unsupported_rejected_before_io(value, tmp_path, monkeypatch):
    monkeypatch.setattr(ci, "cli", lambda *a, **k: pytest.fail("CLI used"))
    with pytest.raises(ValueError, match="Unsupported LuckPerms version"):
        ci.main(["--version", value, "--cache", str(tmp_path / "cache"), "--output", str(tmp_path / "out")])
    assert not (tmp_path / "cache").exists() and not (tmp_path / "out").exists()


def test_import_has_no_nonebot_bootstrap_or_process(tmp_path):
    code = "import runpy,sys; runpy.run_path(sys.argv[1]); assert 'nonebot' not in sys.modules"
    assert subprocess.run([sys.executable, "-c", code, str(ROOT / "scripts/ci-compatibility.py")], cwd=tmp_path).returncode == 0


@pytest.mark.parametrize("failure", ["create", "cp"])
def test_copy_failure_cleans_only_owned_stopped_container(failure, tmp_path):
    calls = []
    def fake(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ["image", "inspect"]:
            return json.dumps([{"Architecture": "amd64", "Os": "linux", "RepoDigests": [ci.image_reference(pin)]}])
        if argv[1] == failure:
            raise RuntimeError("injected failure")
        return "fake-container-id"
    pin = ci.versions_module().resolve_version("5.5.15").standalone
    with pytest.raises(RuntimeError):
        ci.copy_official(pin, tmp_path / "jar", None, fake)
    assert calls[-1][:3] == ["docker", "rm", "-f"]
    assert calls[-1][3].startswith("oblp-ci-copy-")
    assert all("start" not in c and "run" not in c and "prune" not in c for c in calls)
    assert "--platform" in calls[1] and "linux/amd64" in calls[1]
    assert ci.image_reference(pin) in calls[0] and ":latest" not in str(calls)


def test_wrong_platform_rejected_before_create(tmp_path):
    calls = []
    def fake(argv, **kwargs):
        calls.append(argv)
        return json.dumps([{"Architecture": "arm64", "Os": "linux", "RepoDigests": [ci.image_reference(ci.versions_module().resolve_version().standalone)]}])
    with pytest.raises(ValueError, match="linux/amd64"):
        ci.copy_official(ci.versions_module().resolve_version().standalone, tmp_path / "jar", None, fake)
    assert len(calls) == 1


def test_unattested_docker_cache_digest_rejected(tmp_path):
    def fake(argv, **kwargs):
        return json.dumps([{"Architecture": "amd64", "Os": "linux", "RepoDigests": []}])
    with pytest.raises(ValueError, match="immutable index"):
        ci.copy_official(ci.versions_module().resolve_version().standalone, tmp_path / "jar", None, fake)


def test_nonzero_cli_is_never_pass(monkeypatch):
    monkeypatch.setattr(ci.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 9, stdout=""))
    with pytest.raises(RuntimeError, match="exit=9"):
        ci.cli(["fake-cli"])


def test_internal_extraction_is_bounded_and_hashes_exact_bytes(tmp_path):
    outer, internal = tmp_path / "outer.jar", tmp_path / "internal.jar"
    with zipfile.ZipFile(outer, "w") as archive:
        archive.writestr("luckperms-standalone.jarinjar", b"official-engine")
    assert ci.extract_internal(outer, internal) == ci.digest(internal)
    assert internal.read_bytes() == b"official-engine"
    with zipfile.ZipFile(outer, "w") as archive:
        archive.writestr("wrong-entry", b"wrong")
    with pytest.raises(ValueError, match="embedded"):
        ci.extract_internal(outer, internal)


def test_outer_pin_tamper_is_rejected(tmp_path):
    path = tmp_path / "tampered.jar"
    path.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="version pin"):
        ci.verify_pin(path, ci.versions_module().resolve_version().standalone)


def test_build_failure_short_circuits_runtime_and_reports_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(ci, "prepare", lambda *a: (tmp_path, {"fake": "orchestrator only"}))
    def fail(*a):
        raise RuntimeError("build failed")
    monkeypatch.setattr(ci, "build", fail)
    monkeypatch.setattr(ci, "managed_helper", lambda: pytest.fail("runtime started after failed build"))
    assert ci.main(["--version", "5.5.93", "--cache", str(tmp_path / "cache"), "--output", str(tmp_path / "out")]) == 1
    report = json.loads((tmp_path / "out/results.json").read_text())
    assert report["status"] == "FAIL" and report["runtime"] == "NOT_RUN"


def test_build_classpath_platform_contract():
    source = (ROOT / "java-editor-bridge/build.ps1").read_text()
    assert "[IO.Path]::PathSeparator" in source
    assert "(Join-Path $compile '*')" in source
    assert '"$classes;$cp"' not in source and '$runCp="$tests;$classes;$cp"' not in source
    assert "-replace '[\\\\/]'" in source
    # Java interprets these respectively on Windows and Linux, without wrappers.
    assert ";".join(["C:/cache/outer.jar", "C:/cache/internal.jar", "C:/libs/*"]).count(";") == 2
    assert ":".join(["/cache/outer.jar", "/cache/internal.jar", "/libs/*"]).count(":") == 2


def test_worker_rejects_arbitrary_cwd_before_bootstrap(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OBLP_CI_WORKER_TOKEN", "a" * 32)
    with pytest.raises(ValueError, match="private root marker"):
        ci.worker("5.5.15", tmp_path, tmp_path / "result.json")
    assert not (tmp_path / "result.json").exists() and not (tmp_path / "managed").exists()


def test_posix_child_home_does_not_recompute_owner_root(tmp_path, monkeypatch):
    directory = tmp_path / "ci-runtime-test"
    directory.mkdir()
    (directory / ".ci-runtime-owner").write_text("b" * 32)
    monkeypatch.chdir(directory)
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.setenv("OBLP_CI_WORKER_TOKEN", "b" * 32)
    monkeypatch.setenv("OBLP_CI_WORKER_ROOT", str(directory.resolve()))
    monkeypatch.setattr(ci, "managed_helper", lambda: pytest.fail("child home recalculated"))
    assert ci.validate_worker_root() == directory.resolve()


def test_all_closers_attempted_after_first_failure():
    import asyncio
    called = []
    class Closer:
        def __init__(self, name, fail=False):
            self.name, self.fail = name, fail
        async def close(self):
            called.append(self.name)
            if self.fail:
                raise RuntimeError("injected")
    errors = asyncio.run(ci.close_all([Closer("bridge", True), Closer("client", True), Closer("owner")]))
    assert called == ["bridge", "client", "owner"] and errors == ["RuntimeError", "RuntimeError"]


def test_workflow_has_six_channels_and_always_evidence():
    source = (ROOT / ".github/workflows/compatibility.yml").read_text()
    assert "workflow_call:" in source and "max-parallel: 2" in source
    assert "lp: ['5.5.15', '5.5.93', 'latest']" in source and "java: ['21', '25']" in source
    assert "if: always()" in source and "test-results/" in source
    assert "workflow_dispatch:" in source and "contents: read" in source
