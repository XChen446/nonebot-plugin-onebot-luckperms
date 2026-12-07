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


@pytest.mark.parametrize("flags", [[], ["--prepare-only"], ["--phase", "build"]])
@pytest.mark.parametrize("value", ["5.5.94", " 5.5.93", "../5.5.15"])
def test_unsupported_rejected_before_io(value, tmp_path, monkeypatch, flags):
    monkeypatch.setattr(ci, "cli", lambda *a, **k: pytest.fail("CLI used"))
    def lookup(property_name, *, java_executable, use_env):
        pytest.fail("Java property queried before version rejection")
    monkeypatch.setattr(ci.java_utilities, "lookup_property", lookup)
    with pytest.raises(ValueError, match="Unsupported LuckPerms version"):
        ci.main(["--version", value, "--cache", str(tmp_path / "cache"), "--output", str(tmp_path / "out")] + flags)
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


def test_runtime_uses_private_copy_for_persistent_cache_locks():
    source = (ROOT / 'scripts/ci-compatibility.py').read_text()
    assert "private_artifacts = directory / 'artifacts'" in source
    assert 'shutil.copytree(cache / \'artifacts\', private_artifacts)' in source
    # Paths are constructor arguments now; the plugin exposes no path settings.
    assert 'cache_dir=str(private_artifacts)' in source
    assert 'oblp_standalone_cache_dir' not in source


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


def fake_suites(output):
    output.mkdir(parents=True, exist_ok=True)
    items = [dict(suite=s, checks=2, exit_code=0, result='PASS', stdout=['PASS 2 checks']) for s in ci.SUITES]
    (output / 'java-suites.json').write_text(json.dumps(items))
    (output / 'official-abi-refs.txt').write_text('Method|official|exact|()V')
    return items


@pytest.mark.parametrize('fault', ['missing', 'zero', 'nonzero', 'raw_missing', 'duplicate'])
def test_six_suite_evidence_fail_closed(tmp_path, fault):
    items = fake_suites(tmp_path)
    if fault == 'missing': items.pop()
    elif fault == 'zero': items[0].update(checks=0, stdout=['PASS 0 checks'])
    elif fault == 'nonzero': items[0]['exit_code'] = 1
    elif fault == 'raw_missing': items[0]['stdout'] = ['not actually executed']
    else: items[0]['stdout'].append('PASS 2 replay')
    (tmp_path / 'java-suites.json').write_text(json.dumps(items))
    with pytest.raises(ValueError): ci.suite_summary(tmp_path)


def test_six_suite_abi_adds_actual_method_and_field_counts(tmp_path):
    items = fake_suites(tmp_path)
    items[3].update(checks=7, stdout=['PASS 5 exact official method/constructor refs + 2 field refs lp-5.5.93'])
    (tmp_path / 'java-suites.json').write_text(json.dumps(items))
    assert ci.suite_summary(tmp_path)[3]['checks'] == 7


def phase_args(tmp_path, phase, version='5.5.93'):
    return ['--phase', phase, '--version', version, '--cache', str(tmp_path / 'cache'), '--output', str(tmp_path / 'out')]


def fake_phase_prepare(tmp_path, monkeypatch):
    prepared = tmp_path / 'cache/lp-5.5.93'
    def prepare(*args):
        prepared.mkdir(parents=True)
        (prepared / 'official.jar').write_bytes(b'official fixed bytes')
        return prepared, {'offline': True}
    monkeypatch.setattr(ci, 'prepare', prepare)
    assert ci.main(phase_args(tmp_path, 'prepare')) == 0
    return prepared


def test_prepare_only_is_not_final_pass_and_no_build(tmp_path, monkeypatch):
    fake_phase_prepare(tmp_path, monkeypatch)
    report = json.loads((tmp_path / 'out/results.json').read_text())
    assert report['status'] == 'INCOMPLETE' and report['stages']['COMPILE'] == 'NOT_RUN'
    monkeypatch.setattr(ci, 'build', lambda *a: pytest.fail('premature build'))
    assert ci.main(phase_args(tmp_path, 'finalize')) == 1


@pytest.mark.parametrize('fault', ['input', 'state_sha', 'source', 'channel'])
def test_phase_handoff_rejects_tampered_hash_before_execution(tmp_path, monkeypatch, fault):
    prepared = fake_phase_prepare(tmp_path, monkeypatch)
    path = tmp_path / 'out/phase-state.json'
    env = json.loads(path.read_text())
    if fault == 'input': (prepared / 'official.jar').write_bytes(b'wrong input')
    elif fault == 'state_sha':
        env['state']['report']['version'] = '5.5.15'
        path.write_text(json.dumps(env))
    elif fault == 'source': monkeypatch.setattr(ci, 'source_hashes', lambda: {'wrong': True})
    monkeypatch.setattr(ci, 'build', lambda *a: pytest.fail('tampered phase executed'))
    args = phase_args(tmp_path, 'build', '5.5.15' if fault == 'channel' else '5.5.93')
    assert ci.main(args) == 1
    assert json.loads((tmp_path / 'out/results.json').read_text())['status'] == 'FAIL'


def test_phase_build_once_and_forged_runtime_pass_rejected(tmp_path, monkeypatch):
    fake_phase_prepare(tmp_path, monkeypatch)
    calls = []
    def build(version, prepared, output):
        calls.append('build')
        fake_suites(output)
        (output / ('editor-bridge-1.0.0-lp-' + version + '.jar')).write_bytes(b'fresh')
        for name in ('test-results.txt', 'production-javap.txt'): (output / name).write_text('raw evidence')
        return {'sha256': ci.digest(output / ('editor-bridge-1.0.0-lp-' + version + '.jar'))}
    monkeypatch.setattr(ci, 'build', build)
    assert ci.main(phase_args(tmp_path, 'build')) == 0
    monkeypatch.setattr(ci, 'prepare', lambda *a: pytest.fail('rediscovery/prepare'))
    monkeypatch.setattr(ci, 'run_runtime', lambda *a, **k: {'status': 'PASS', 'tested_bridge': {'sha256': 'fake'}})
    assert ci.main(phase_args(tmp_path, 'runtimefresh')) == 1
    assert calls == ['build']
    assert json.loads((tmp_path / 'out/results.json').read_text())['status'] == 'FAIL'


def test_mixed_native_log_and_legacy_console_do_not_mask_failure(tmp_path, monkeypatch):
    import io
    log = tmp_path / 'build.log'
    log.write_bytes(b'OBLP_CI_STAGE=ABI\n' + 'javac 中文'.encode('gbk') + b'\n\xff')
    text = ci.log_text(log)
    assert 'OBLP_CI_STAGE=ABI' in text and '\ufffd' in text
    raw = io.BytesIO()
    legacy = io.TextIOWrapper(raw, encoding='gbk', errors='strict')
    monkeypatch.setattr(ci.sys, 'stdout', legacy)
    ci.safe_print(text + '\u05e2')
    legacy.flush()
    assert b'OBLP_CI_STAGE=ABI' in raw.getvalue() and b'\\u05e2' in raw.getvalue()


@pytest.mark.parametrize('evidence', ['invalid_suites', 'mixed_log', 'unreadable_log'])
def test_malformed_failure_evidence_preserves_original_failure_json(tmp_path, monkeypatch, evidence):
    fake_phase_prepare(tmp_path, monkeypatch)
    def fail(version, prepared, output):
        (output / 'build.log').write_bytes(b'OBLP_CI_STAGE=ABI\n\xd3\xff')
        if evidence == 'invalid_suites': (output / 'java-suites.json').write_bytes(b'\xff')
        elif evidence == 'unreadable_log':
            (output / 'build.log').unlink()
            (output / 'build.log').mkdir()
        raise RuntimeError('actual leaf exit=9')
    monkeypatch.setattr(ci, 'build', fail)
    assert ci.main(phase_args(tmp_path, 'build')) == 1
    report = json.loads((tmp_path / 'out/results.json').read_text())
    assert report['status'] == 'FAIL' and report['error_type'] == 'RuntimeError'
    assert report['stages']['ABI' if evidence != 'unreadable_log' else 'COMPILE'] == 'FAIL'


@pytest.mark.parametrize("raw", ["25.0.1+8-LTS", "  21.0.9+10-LTS\n"])
def test_java_toolchain_queries_public_property_once_and_keeps_javac(raw, monkeypatch):
    calls = []
    monkeypatch.setenv("JAVA_HOME", "C:/not-the-explicit-java")
    env = {"PATH": "compile-path", "JAVA_TOOL_OPTIONS": "-Xmx256m"}
    def lookup(property_name, *, java_executable, use_env):
        calls.append((property_name, java_executable, use_env))
        return raw
    def executor(argv, **kwargs):
        calls.append((argv, kwargs))
        return "javac 25.0.1\n"
    monkeypatch.setattr(ci.java_utilities, "lookup_property", lookup)
    assert ci.java_toolchain(executor=executor, env=env) == {
        "java": raw.strip(), "javac": "javac 25.0.1"}
    assert calls == [("java.runtime.version", "java", False),
                     (["javac", "-version"], {"env": env, "timeout": 10})]
    assert ci.os.environ["JAVA_HOME"] == "C:/not-the-explicit-java"


@pytest.mark.parametrize("value", [None, "", " \n", 25, "25.0.1\n25.0.2", 'openjdk version "25.0.1"',
    "TOKEN=private", "https://private.example/key", "\x00opaque", "25.\x00private", "２５.０.１", "25." + "1" * 126])
def test_java_toolchain_rejects_missing_or_non_scalar_property(value, monkeypatch):
    def lookup(property_name, *, java_executable, use_env):
        assert (property_name, java_executable, use_env) == ("java.runtime.version", "java", False)
        return value
    monkeypatch.setattr(ci.java_utilities, "lookup_property", lookup)
    with pytest.raises(ValueError, match="Java runtime version property"):
        ci.java_toolchain(executor=lambda *a, **k: pytest.fail("javac used after invalid Java property"))


def test_java_toolchain_property_error_stops_before_javac(monkeypatch):
    failure = OSError("synthetic missing executable")
    def lookup(property_name, *, java_executable, use_env):
        assert (property_name, java_executable, use_env) == ("java.runtime.version", "java", False)
        raise failure
    monkeypatch.setattr(ci.java_utilities, "lookup_property", lookup)
    with pytest.raises(OSError) as raised:
        ci.java_toolchain(executor=lambda *a, **k: pytest.fail("javac used after query failure"))
    assert raised.value is failure


def test_java_toolchain_keeps_javac_failure(monkeypatch):
    def lookup(property_name, *, java_executable, use_env):
        return "25.0.1+8-LTS"
    def executor(argv, **kwargs):
        assert argv == ["javac", "-version"] and kwargs == {"env": None, "timeout": 10}
        raise RuntimeError("javac exit=9")
    monkeypatch.setattr(ci.java_utilities, "lookup_property", lookup)
    with pytest.raises(RuntimeError, match="javac exit=9"):
        ci.java_toolchain(executor=executor)


def test_build_uses_shared_toolchain_and_fresh_source_receipt(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(ci, "ROOT", tmp_path / "repo")
    monkeypatch.setattr(ci, "test_bridge_helper", lambda: SimpleNamespace(source_sha256=lambda: "a" * 64))
    env = {"PATH": "compile-path"}
    monkeypatch.setattr(ci, "build_environment", lambda: env)
    calls = []
    def lookup(property_name, *, java_executable, use_env):
        calls.append((property_name, java_executable, use_env))
        return "25.0.1+8-LTS\n"
    monkeypatch.setattr(ci.java_utilities, "lookup_property", lookup)
    def executor(argv, **kwargs):
        calls.append((argv, kwargs))
        assert kwargs["env"] is env
        if argv == ["javac", "-version"]:
            assert kwargs == {"env": env, "timeout": 10}
            return "javac 25.0.1\n"
        assert argv == ["pwsh", "-NoProfile", "-File", str(ci.ROOT / "java-editor-bridge/build.ps1"),
                        "-LpVersion", "5.5.93", "-LpCache", str(tmp_path / "cache"),
                        "-OfficialLibs", str(tmp_path / "cache/libs")]
        assert kwargs["cwd"] == ci.ROOT and kwargs["timeout"] is None
        kwargs["log"].write_text("synthetic build evidence")
        artifacts = ci.ROOT / "java-editor-bridge/target/lp-5.5.93"
        artifacts.mkdir(parents=True)
        with zipfile.ZipFile(artifacts / "editor-bridge-1.0.0-lp-5.5.93.jar", "w") as jar:
            jar.writestr("Fixture.class", b"\xca\xfe\xba\xbe\x00\x00\x00\x41")
        for name in ("java-suites.json", "test-results.txt", "official-abi-refs.txt", "production-javap.txt"):
            (artifacts / name).write_text("synthetic raw evidence")
    output = tmp_path / "output"
    output.mkdir()
    evidence = ci.build("5.5.93", tmp_path / "cache", output, executor=executor)
    assert evidence["toolchain"] == {"java": "25.0.1+8-LTS", "javac": "javac 25.0.1"}
    assert calls[0] == ("java.runtime.version", "java", False) and len(calls) == 3
    fresh = output / "editor-bridge-1.0.0-lp-5.5.93.jar"
    assert json.loads(fresh.with_suffix(".source.json").read_text()) == {
        "source_sha256": "a" * 64, "bridge_sha256": ci.digest(fresh), "bridge_size": fresh.stat().st_size}


def test_build_environment_utf8_is_child_only(monkeypatch):
    monkeypatch.delenv('PYTHONIOENCODING', raising=False)
    monkeypatch.setenv('GH_TOKEN', 'fake-download-only')
    assert ci.build_environment()['PYTHONIOENCODING'] == 'utf-8'
    assert 'GH_TOKEN' not in ci.build_environment()
    assert 'PYTHONIOENCODING' not in ci.os.environ


def test_startup_diagnostics_source_is_phase_frozen():
    hashes = ci.source_hashes()['orchestrators']
    assert hashes['startup-diagnostics.py'] == ci.digest(ROOT / 'scripts/startup-diagnostics.py')


@pytest.mark.parametrize('failure', ['startup', 'snapshot', 'cleanup'])
async def test_runtime_observation_preserves_404_404_500_and_primary_failure(tmp_path, monkeypatch, failure):
    import asyncio
    from types import SimpleNamespace
    from nonebot_plugin_onebot_luckperms.standalone import runtime, process, loader
    cache, directory = tmp_path / 'cache', tmp_path / 'worker'
    (cache / 'libs').mkdir(parents=True)
    (cache / 'artifacts').mkdir()
    directory.mkdir()
    monkeypatch.setattr(ci, 'managed_helper', lambda: SimpleNamespace(bootstrap=lambda _: None))
    fresh = directory / 'fresh.jar'
    fresh.write_bytes(b'fixture')
    monkeypatch.setattr(loader, '_validate_jar', lambda _: None)
    monkeypatch.setattr(ci.test_bridge_helper(), 'validate_jar', lambda _: None)
    monkeypatch.setenv('OBLP_CI_FRESH_BRIDGE_SHA256', ci.digest(fresh))
    monkeypatch.setenv('OBLP_CI_FRESH_BRIDGE_SIZE', str(fresh.stat().st_size))
    monkeypatch.setenv('OBLP_CI_SOURCE_SHA256', ci.test_bridge_helper().source_sha256())
    monkeypatch.setattr(ci, 'bridge_summary', lambda _: {'sha256': 'a' * 64})
    original_process, original_loader, original_resolver = runtime.ManagedJavaProcess, runtime.ensure_bridge_resource, runtime.resolve_version
    class Child:
        pid, returncode = 123456, None
        def __init__(self):
            self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
            self.stdout.feed_eof()
            self.stderr.feed_data(b'java.lang.NullPointerException: opaqueSensitiveValue\n\tat org.oblp.editorbridge.BridgeServer.health(BridgeServer.java:123)\n')
            self.stderr.feed_eof()
            self.exited = asyncio.Event()
        async def wait(self):
            await self.exited.wait()
            return self.returncode
        def finish(self):
            self.returncode = 0
            self.exited.set()
    child = Child()
    async def spawn(*args, **kwargs):
        return child
    monkeypatch.setattr(process.asyncio, 'create_subprocess_exec', spawn)
    responses = []
    class Response:
        def __init__(self, status):
            self.status = status
        @property
        def content(self):
            pytest.fail('failure body read')
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
    class Session:
        def get(self, *args, **kwargs):
            response = Response([404, 404, 500][len(responses)])
            responses.append(response)
            return response
    async def fake_start(self, spec):
        assert runtime.ManagedJavaProcess is not original_process
        assert process.ManagedJavaProcess is original_process
        self._process = runtime.ManagedJavaProcess()
        monkeypatch.setattr(self._process, '_signal', lambda kill: child.finish())
        await self._process._start_argv(('java', '-jar', 'fixture'), None, {'OBLP_EDITOR_BRIDGE_KEY': 'opaqueSensitiveValue'}, 1)
        await asyncio.gather(*self._process._drainers)
        self._rest_url = 'private-not-exported'
        for i in range(2):
            with pytest.raises(runtime._ManagedNotReady):
                await self._health(Session(), self._rest_url, 'private-not-exported')
        await self._health(Session(), self._rest_url, 'private-not-exported')
    monkeypatch.setattr(runtime.ManagedStandalone, '_start', fake_start)
    diagnostics = ci.startup_diagnostics_helper()
    if failure == 'snapshot':
        def fail_snapshot(_):
            raise ValueError('private snapshot payload')
        monkeypatch.setattr(diagnostics, 'snapshot', fail_snapshot)
    if failure == 'cleanup':
        original_close = ci.close_all
        async def fail_cleanup(resources):
            await original_close(resources)
            return ['ValueError']
        monkeypatch.setattr(ci, 'close_all', fail_cleanup)
    report = {}
    with pytest.raises(runtime.ManagedStandaloneError, match='authentication/status'):
        await ci.runtime_case('5.5.93', cache, directory, report, fresh)
    assert [item['status'] for item in report['health_observations']] == [404, 404, 500]
    assert len(responses) == 3 and child.returncode is not None
    assert runtime.ManagedJavaProcess is original_process
    assert runtime.ensure_bridge_resource is original_loader and runtime.resolve_version is original_resolver
    assert 'private' not in json.dumps(report) and 'opaqueSensitiveValue' not in json.dumps(report)
    assert report['stages']['STARTUP'] == 'FAIL'
    if failure == 'snapshot':
        assert report['startup_diagnostics']['observer_failure_class'] == 'ValueError'
    else:
        assert report['startup_diagnostics']['stderr']['frames'][0]['line'] == 123
        assert report['startup_diagnostics']['tested_bridge_sha256'] == 'a' * 64
    if failure == 'cleanup':
        assert report['cleanup_failure_class'] == 'RuntimeError'


def test_worker_write_failure_does_not_mask_leaf_class(tmp_path, monkeypatch):
    monkeypatch.setattr(ci, 'validate_worker_root', lambda: tmp_path)
    async def fail(*args):
        raise ValueError('private leaf payload')
    monkeypatch.setattr(ci, 'runtime_case', fail)
    output = []
    monkeypatch.setattr(ci, 'safe_print', output.append)
    assert ci.worker('5.5.93', tmp_path, tmp_path / 'missing/result.json') == 1
    report = json.loads(output[0].removeprefix(ci.RESULT_PREFIX))
    assert report['error_type'] == 'ValueError' and report['result_write_failure_class'] == 'FileNotFoundError'
    assert 'private' not in output[0]


def test_workflow_has_six_channels_and_always_evidence():
    import yaml
    source = (ROOT / ".github/workflows/compatibility.yml").read_text()
    workflow = yaml.load(source, Loader=yaml.BaseLoader)
    assert "workflow_call" in workflow["on"] and "workflow_dispatch" in workflow["on"]
    job = workflow["jobs"]["compatibility"]
    assert job["strategy"]["max-parallel"] == "2"
    assert job["strategy"]["matrix"]["lp"] == ['5.5.15', '5.5.93', 'latest']
    assert job["strategy"]["matrix"]["java"] == ['21', '25']
    assert "always()" in source and "test-results/" in source
    assert workflow["permissions"]["contents"] == "read"


@pytest.mark.parametrize("local_mode", ["default", "missing_attested", "missing_proof"])
async def test_runtime_missing_bridge_calls_same_loader_without_source_proof_fabrication(tmp_path, monkeypatch, local_mode):
    from types import SimpleNamespace
    from nonebot_plugin_onebot_luckperms.standalone import runtime, loader
    cache, directory = tmp_path / "cache", tmp_path / "worker"
    (cache / "libs").mkdir(parents=True)
    (cache / "artifacts").mkdir()
    directory.mkdir()
    monkeypatch.setattr(ci, "managed_helper", lambda: SimpleNamespace(bootstrap=lambda _: None))
    for key in ("OBLP_CI_FRESH_BRIDGE_SHA256", "OBLP_CI_FRESH_BRIDGE_SIZE", "OBLP_CI_SOURCE_SHA256"):
        monkeypatch.delenv(key, raising=False)
    fresh = None if local_mode == "default" else directory / "missing.jar"
    if local_mode == "missing_attested":
        monkeypatch.setenv("OBLP_CI_FRESH_BRIDGE_SHA256", "a" * 64)
        monkeypatch.setenv("OBLP_CI_FRESH_BRIDGE_SIZE", "123")
        monkeypatch.setenv("OBLP_CI_SOURCE_SHA256", ci.test_bridge_helper().source_sha256())
    calls = []
    async def download(selected, cache_dir, *, local=None):
        calls.append(local)
        assert selected == "5.5.93" and cache_dir == directory / "artifacts"
        raise loader.BridgeResourceError("fake Release asset missing")
    monkeypatch.setattr(runtime, "ensure_bridge_resource", download)
    async def start(self):
        await runtime.ensure_bridge_resource("5.5.93", directory / "artifacts")
    async def close(self):
        pass
    monkeypatch.setattr(runtime.ManagedStandalone, "start", start)
    monkeypatch.setattr(runtime.ManagedStandalone, "close", close)
    report = {}
    with pytest.raises(ValueError if local_mode == "missing_proof" else loader.BridgeResourceError):
        await ci.runtime_case("5.5.93", cache, directory, report, fresh)
    assert runtime.ensure_bridge_resource is download
    assert "tested_bridge" not in report  # no downloaded/local bytes observed
    if local_mode == "missing_proof":
        assert not calls and not (directory / "managed").exists()
    elif local_mode == "default":
        assert calls == [None] and "expected_bridge_sha256" not in report
        assert "no source-build attestation" in report["runtime_profile"]
    else:
        assert len(calls) == 1 and calls[0].path == fresh
        assert calls[0].sha256 == "a" * 64 and calls[0].size == 123


def test_parent_runtime_missing_source_receipt_never_invents_attestation(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(ci, "managed_helper", lambda: SimpleNamespace(cache_home=lambda: tmp_path / "home"))
    monkeypatch.setattr(ci, "cli", lambda *a, **k: pytest.fail("unattested worker spawned"))
    fresh = tmp_path / "missing.jar"
    with pytest.raises(ValueError, match="Missing bounded"):
        ci.run_runtime("5.5.93", tmp_path, tmp_path, fresh)
    assert not fresh.with_suffix(".source.json").exists()


async def test_existing_ci_build_filename_uses_real_loader_without_network(tmp_path, monkeypatch):
    import hashlib
    import io
    import aiohttp
    from nonebot_plugin_onebot_luckperms.standalone.loader import LocalBridge, ensure_bridge_resource
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as jar:
        jar.writestr("extension.json", '{"class":"org.oblp.editorbridge.EditorBridgeExtension"}')
        for name in ("EditorBridgeExtension", "LpProfile", "BridgeServer"):
            jar.writestr("org/oblp/editorbridge/" + name + ".class", b"\xca\xfe\xba\xbe\x00\x00\x00\x41")
    raw = stream.getvalue()
    fresh = tmp_path / "editor-bridge-1.0.0-lp-5.5.93.jar"
    fresh.write_bytes(raw)
    ci.record_bridge_build(fresh, ci.test_bridge_helper().source_sha256(), ci.digest(fresh))
    assert json.loads(fresh.with_suffix(".source.json").read_text())["bridge_size"] == len(raw)
    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: pytest.fail("local CI bridge opened network session"))
    resource = await ensure_bridge_resource("5.5.93", tmp_path / "cache",
        local=LocalBridge(fresh, hashlib.sha256(raw).hexdigest(), len(raw)))
    assert resource.content == raw and resource.filename == "editor-bridge-lp-5.5.93.jar"
    assert not (tmp_path / "cache").exists()


def test_runtime_worker_never_wraps_download_or_entire_runtime_in_deadline(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    monkeypatch.setattr(ci, "validate_worker_root", lambda: tmp_path)
    called = []
    async def runtime(*args):
        called.append(args[0])
    monkeypatch.setattr(ci, "runtime_case", runtime)
    monkeypatch.setattr(ci, "asyncio", SimpleNamespace(run=asyncio.run,
        wait_for=lambda *a, **k: pytest.fail("runtime download wrapped in deadline")))
    monkeypatch.setattr(ci, "safe_print", lambda _: None)
    assert ci.worker("5.5.93", tmp_path, tmp_path / "result.json") == 0
    assert called == ["5.5.93"]


def test_official_docker_pull_has_no_total_download_timeout(tmp_path):
    calls = []
    pin = ci.versions_module().resolve_version("5.5.93").standalone
    def executor(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1:3] == ["image", "inspect"]:
            if len(calls) == 1:
                raise RuntimeError("not cached")
            return json.dumps([{"Architecture": "arm64", "Os": "linux", "RepoDigests": [ci.image_reference(pin)]}])
        assert argv[1] == "pull" and kwargs == {"timeout": None}
    with pytest.raises(ValueError, match="linux/amd64"):
        ci.copy_official(pin, tmp_path / "jar", None, executor)
    assert [argv[1] for argv, _ in calls] == ["image", "pull", "image"]
