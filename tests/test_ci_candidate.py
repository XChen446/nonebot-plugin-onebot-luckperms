"""Offline candidate controls, not mocked official behavioral acceptance."""
import asyncio
from dataclasses import asdict
import importlib.util
import json
from pathlib import Path
import sys
import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('ci_candidate_tests', ROOT / 'scripts/ci-candidate.py')
ci = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ci
spec.loader.exec_module(ci)


def snapshot(version='5.5.94'):
    return ci.CandidateSnapshot(version, 'a'*40, 'sha256:'+'b'*64, 'sha256:'+'c'*64,
        'sha256:'+'d'*64, 'sha256:'+'e'*64, 1, {})


def test_latest_independent_route(tmp_path, monkeypatch):
    compat = ci.compatibility()
    monkeypatch.setattr(compat, 'candidate_helper', lambda: ci)
    called = []
    monkeypatch.setattr(ci, 'main', lambda argv: called.append(argv) or 7)
    assert compat.main(['--version','latest','--cache',str(tmp_path),'--output',str(tmp_path)]) == 7
    assert called
    # CI keeps its own candidate route for latest. The runtime no longer answers
    # for latest offline at all, so the two cannot be confused.
    with pytest.raises(ValueError):
        compat.versions_module().resolve_version('latest')


@pytest.mark.parametrize('version', ['5.5.94', '5.5.93', '5.5.14'])
def test_source_copy_exact_guard_allowlist(tmp_path, version):
    source = ci.candidate_source_copy(tmp_path, version)
    profile = (source / ('src/profile/'+version+'/java/org/oblp/editorbridge/LpProfile.java')).read_text()
    assert 'VERSION="'+version+'", ID="lp-'+version+'"' in profile
    assert 'VERSION.equals(actual)' in profile and 'new BytesocksClient(new OkHttpClient(),' in profile
    assert 'getDeclaredConstructor' not in profile
    assert "[ValidateSet('"+version+"')]" in (source/'build.ps1').read_text()
    assert set(p.name for p in source.iterdir()) == {'src','build.ps1'}
    assert not list(source.rglob('.env'))
    fixtures = (source/'src/test/java/org/oblp/editorbridge/ProfileTests.java').read_text()
    rejection = fixtures[fixtures.index('for(String v:List.of('):fixtures.index(')) {')]
    assert '"'+version+'",' not in rejection


@pytest.mark.parametrize("version", ["5.5.93", "5.5.94"])
def test_candidate_build_uses_shared_toolchain_once_and_preserves_build_contract(tmp_path, monkeypatch, version):
    import zipfile
    c = ci.compatibility()
    env = {"PATH": "compile-path", "JAVA_TOOL_OPTIONS": "-Xmx256m"}
    monkeypatch.setattr(c, "build_environment", lambda: env)
    calls, helpers = [], []
    original_toolchain = c.java_toolchain
    def toolchain(*, executor, env):
        helpers.append(env)
        return original_toolchain(executor=executor, env=env)
    monkeypatch.setattr(c, "java_toolchain", toolchain)
    def lookup(property_name, *, java_executable, use_env):
        calls.append((property_name, java_executable, use_env))
        return "25.0.1+8-LTS\n"
    monkeypatch.setattr(c.java_utilities, "lookup_property", lookup)
    def executor(argv, **kwargs):
        calls.append((argv, kwargs))
        assert kwargs["env"] is env
        if argv == ["javac", "-version"]:
            assert kwargs == {"env": env, "timeout": 10}
            return "javac 25.0.1\n"
        source = kwargs["cwd"]
        assert argv == ["pwsh", "-NoProfile", "-File", str(source / "build.ps1"),
                        "-LpVersion", version, "-LpCache", str(tmp_path / "cache"),
                        "-OfficialLibs", str(tmp_path / "cache/libs")]
        assert kwargs["timeout"] is None
        assert (source / f"src/profile/{version}/java/org/oblp/editorbridge/LpProfile.java").is_file()
        kwargs["log"].write_text("synthetic build evidence")
        artifacts = source / "target" / ("lp-" + version)
        artifacts.mkdir(parents=True)
        with zipfile.ZipFile(artifacts / f"editor-bridge-1.0.0-lp-{version}.jar", "w") as jar:
            jar.writestr("Fixture.class", b"\xca\xfe\xba\xbe\x00\x00\x00\x41")
        for name in ("java-suites.json", "test-results.txt", "official-abi-refs.txt", "production-javap.txt"):
            (artifacts / name).write_text("synthetic raw evidence")
    cache, output = tmp_path / "cache", tmp_path / "output"
    cache.mkdir()
    output.mkdir()
    manifest = cache / "candidate.json"
    manifest.write_text(json.dumps({"spec": {"version": version}}))
    fresh, evidence = ci.build_candidate(cache, output, version, executor=executor)
    assert helpers == [env]
    assert calls[0] == ("java.runtime.version", "java", False) and len(calls) == 3
    assert evidence["toolchain"] == {"java": "25.0.1+8-LTS", "javac": "javac 25.0.1"}
    assert evidence["profile"] == "lp-" + version
    assert json.loads(manifest.read_text()) == {"spec": {"version": version},
        "bridge_sha256": c.digest(fresh), "bridge_size": fresh.stat().st_size,
        "source_sha256": c.test_bridge_helper().source_sha256()}
    assert not list(output.glob("ci-source-*"))


def test_copy_layer_map_not_number():
    layer={'digest':'sha256:'+'e'*64,'size':1,'mediaType':'application/vnd.oci.image.layer.v1.tar+gzip'}
    manifest={'layers':[layer]}
    image={'rootfs':{'diff_ids':['one']},'history':[{'empty_layer':True},{'created_by':'COPY luckperms-standalone.jar /opt/luckperms/ # buildkit'}]}
    assert ci.copy_layer(manifest,image)==layer
    image['history'].append(image['history'][-1])
    with pytest.raises(ValueError): ci.copy_layer(manifest,image)


def test_wrong_docker_identity_rejected_before_create(tmp_path):
    calls=[]
    def fake(argv, **kwargs):
        calls.append(argv)
        return json.dumps([{'Os':'linux','Architecture':'amd64','Id':'wrong','RepoDigests':['ghcr.io/luckperms/luckperms@'+snapshot().index_digest]}])
    with pytest.raises(ValueError,match='attest'): ci._copy_candidate(snapshot(),tmp_path/'jar',tmp_path,fake)
    assert len(calls)==1


def test_discovery_fail_never_reads_old_stage(tmp_path, monkeypatch):
    (tmp_path/'build.log').write_text('OBLP_CI_STAGE=ABI')
    (tmp_path/'fresh-runtime.json').write_text('{"stage":"BEHAVIOR"}')
    monkeypatch.setattr(ci,'discover_latest',lambda: (_ for _ in ()).throw(ValueError()))
    assert ci.main(['--cache',str(tmp_path/'cache'),'--output',str(tmp_path)])==1
    report=json.loads((tmp_path/'results.json').read_text())
    assert report['stage']=='DISCOVERY' and report['stages']['ABI']=='NOT_RUN'
    assert not (tmp_path/'cache').exists()


def test_phase_latest_discovery_failure_is_actual_stage(tmp_path, monkeypatch):
    monkeypatch.setattr(ci.compatibility(), 'candidate_helper', lambda: ci)
    monkeypatch.setattr(ci, 'discover_latest', lambda: (_ for _ in ()).throw(ValueError('discovery failure')))
    assert ci.main(['--phase', 'prepare', '--cache', str(tmp_path / 'cache'), '--output', str(tmp_path / 'out')]) == 1
    report = json.loads((tmp_path / 'out/results.json').read_text())
    assert report['stage'] == 'DISCOVERY' and report['stages']['DISCOVERY'] == 'FAIL'
    assert report['stages']['PREPARE'] == 'NOT_RUN'


def test_unknown_reaches_compile_and_reports_abi_error(tmp_path, monkeypatch):
    monkeypatch.setattr(ci,'discover_latest',lambda:snapshot())
    calls=[]
    def prepare(*args):
        calls.append('prepare')
        return tmp_path,type('Spec',(),{'version':'5.5.94'})(),{}
    def build(*args):
        calls.append('compile')
        raise ci.CandidateBuildError('ABI')
    monkeypatch.setattr(ci,'prepare_candidate',prepare)
    monkeypatch.setattr(ci,'build_candidate',build)
    assert ci.main(['--cache',str(tmp_path),'--output',str(tmp_path/'out')])==1
    report=json.loads((tmp_path/'out/results.json').read_text())
    assert calls==['prepare','compile'] and report['stage']=='ABI'
    assert report['stages']['COMPILE']=='PASS' and report['stages']['ABI']=='FAIL'


def test_worker_rejects_unmarked_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError,match='private root marker'): ci.validate_worker_candidate(tmp_path/'candidate.json')


def test_health_real_transport_strict_candidate():
    class Client:
        async def _request(self, method, route):
            assert (method,route)==('GET','/health')
            return {'healthy':True,'version':'2','mode':'trust_realtime','luckPermsVersion':'5.5.94','profile':'lp-5.5.94'}
    client=Client()
    assert asyncio.run(ci.candidate_health(client,'5.5.94'))['healthy']
    assert client._contract==('2','trust_realtime')
    with pytest.raises(ValueError): asyncio.run(ci.candidate_health(client,'5.5.93'))


def test_latest_phase_handoff_one_discovery_one_build_and_raw_runtime(tmp_path, monkeypatch):
    c = ci.compatibility()
    monkeypatch.setattr(c, 'candidate_helper', lambda: ci)
    calls = []
    def discovery():
        calls.append('discovery')
        return snapshot()
    monkeypatch.setattr(ci, 'discover_latest', discovery)
    def prepare(cache, snap):
        calls.append('prepare')
        path = cache / 'ci-candidate-offline'
        path.mkdir(parents=True)
        (path / 'official.jar').write_bytes(b'fixed official')
        (path / 'candidate.json').write_text(json.dumps({'snapshot': asdict(snap), 'spec': {'version': snap.version}}))
        return path, type('Spec', (), {'version': snap.version})(), {}
    monkeypatch.setattr(ci, 'prepare_candidate', prepare)
    monkeypatch.setattr(ci, 'read_candidate', lambda path, cache, **k: type('Spec', (), {'version': '5.5.94'})())
    def build(prepared, output, version):
        calls.append('build')
        fresh = output / ('editor-bridge-1.0.0-lp-' + version + '.jar')
        fresh.write_bytes(b'fresh')
        items = [dict(suite=s, checks=2, exit_code=0, result='PASS', stdout=['PASS 2 checks']) for s in c.SUITES]
        (output / 'java-suites.json').write_text(json.dumps(items))
        for name in ('official-abi-refs.txt', 'test-results.txt', 'production-javap.txt'):
            (output / name).write_text('nonempty raw fixture')
        data = json.loads((prepared / 'candidate.json').read_text())
        data['bridge_sha256'] = c.digest(fresh)
        (prepared / 'candidate.json').write_text(json.dumps(data))
        return fresh, {'sha256': c.digest(fresh)}
    monkeypatch.setattr(ci, 'build_candidate', build)
    def runtime(version, prepared, output, fresh, candidate=None):
        calls.append('runtime')
        assert version == '5.5.94' and candidate == prepared / 'candidate.json'
        report = dict(status='PASS', stages={s: 'PASS' for s in ('STARTUP', 'BEHAVIOR', 'CLEANUP')},
                      owned_pid_reaped_ports_closed='PASS', expiry_and_context_raw_readback='PASS',
                      tested_bridge={'sha256': c.digest(fresh)})
        (output / 'fresh-runtime.json').write_text(json.dumps(report))
        return report
    monkeypatch.setattr(c, 'run_runtime', runtime)
    base = ['--version', 'latest', '--cache', str(tmp_path / 'cache'), '--output', str(tmp_path / 'out')]
    for phase in ('prepare', 'build', 'runtimefresh', 'finalize'):
        assert ci.main(base + ['--phase', phase]) == 0
    report = json.loads((tmp_path / 'out/results.json').read_text())
    assert calls == ['discovery', 'prepare', 'build', 'runtime']
    assert report['status'] == 'PASS' and report['version'] == '5.5.94'
    assert 'bundled_smoke' not in report and 'not embedded' in report['release_resources']
    assert all(report['stages'][s] == 'PASS' for s in ci.STAGES)


def test_manifest_pin_mismatch(tmp_path):
    doc={'snapshot':asdict(snapshot()),'spec':asdict(ci.compatibility().versions_module().resolve_version('5.5.93'))}
    path=tmp_path/'candidate.json'
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError,match='snapshot/pin mismatch'): ci.read_candidate(path,tmp_path)


@pytest.mark.parametrize("fault", [None, "source", "size", "digest"])
async def test_candidate_missing_bridge_uses_shared_loader_exact_scope_and_restores(tmp_path, monkeypatch, fault):
    from types import SimpleNamespace
    from nonebot_plugin_onebot_luckperms.standalone import runtime, versions, loader
    manifest, fresh = tmp_path / "candidate.json", tmp_path / "missing.jar"
    data = {"bridge_sha256": "a" * 64, "bridge_size": 123,
            "source_sha256": ci.compatibility().test_bridge_helper().source_sha256()}
    if fault == "source": data["source_sha256"] = "b" * 64
    elif fault == "size": data["bridge_size"] = 0
    elif fault == "digest": del data["bridge_sha256"]
    manifest.write_text(json.dumps(data))
    spec = SimpleNamespace(version="5.5.999")
    monkeypatch.setattr(ci, "validate_worker_candidate", lambda _: manifest)
    monkeypatch.setattr(ci, "read_candidate", lambda *a, **k: spec)
    resolver, version_resolver = runtime.resolve_version, versions.resolve_version
    calls = []
    async def download(selected, cache_dir, *, local=None):
        calls.append(local)
        assert selected == "5.5.999" and versions.resolve_version(selected) is spec
        with pytest.raises(ValueError):
            versions.resolve_version("5.5.998")
        raise loader.BridgeResourceError("fake future Release asset absent")
    monkeypatch.setattr(runtime, "ensure_bridge_resource", download)
    if fault is not None:
        with pytest.raises(ValueError, match="parent-attested"):
            with ci.activate_candidate(manifest, tmp_path, fresh):
                pytest.fail("invalid candidate activated")
        assert not calls
    else:
        with ci.activate_candidate(manifest, tmp_path, fresh):
            with pytest.raises(loader.BridgeResourceError, match="Release asset absent"):
                await runtime.ensure_bridge_resource("5.5.999", tmp_path)
            with pytest.raises(ValueError, match="exact attested"):
                await runtime.ensure_bridge_resource("5.5.93", tmp_path)
        assert len(calls) == 1 and calls[0].path == fresh and calls[0].size == 123
    assert runtime.ensure_bridge_resource is download
    assert runtime.resolve_version is resolver and versions.resolve_version is version_resolver


def test_candidate_discovery_explicitly_has_no_probe_or_session_download_deadline(monkeypatch):
    import aiohttp
    from types import SimpleNamespace
    seen = {}
    class Session:
        def __init__(self, **kwargs):
            timeout = kwargs["timeout"]
            assert all(getattr(timeout, key) is None for key in ("total", "connect", "sock_connect", "sock_read"))
            assert kwargs["trust_env"] is False and kwargs["auto_decompress"] is False
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            pass
    def budget(**kwargs):
        assert kwargs == {"timeout": None}
        return "explicit-unbounded-download-budget"
    def transport(session, *, budget):
        seen["budget"] = budget
        return "fake transport"
    async def discover(value):
        assert value == "fake transport"
        return snapshot()
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    monkeypatch.setattr(ci, "upstream", lambda: SimpleNamespace(ReadRetryBudgetAsync=budget, Transport=transport))
    monkeypatch.setattr(ci, "_discover", discover)
    monkeypatch.setattr(ci, "asyncio", SimpleNamespace(run=asyncio.run,
        wait_for=lambda *a, **k: pytest.fail("candidate discovery wrapped in deadline")))
    assert ci.discover_latest().version == "5.5.94"
    assert seen == {"budget": "explicit-unbounded-download-budget"}


def test_candidate_docker_pull_has_no_total_download_timeout(tmp_path):
    calls = []
    def executor(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1:3] == ["image", "inspect"]:
            if len(calls) == 1:
                raise RuntimeError("not cached")
            return json.dumps([{"Os": "linux", "Architecture": "amd64", "Id": "wrong", "RepoDigests": []}])
        assert argv[1] == "pull" and kwargs == {"timeout": None}
    with pytest.raises(ValueError, match="attest"):
        ci._copy_candidate(snapshot(), tmp_path / "jar", tmp_path, executor)
    assert [argv[1] for argv, _ in calls] == ["image", "pull", "image"]


async def test_candidate_local_zip_uses_original_loader_and_restores_every_seam(tmp_path, monkeypatch):
    import hashlib
    import io
    import zipfile
    import aiohttp
    from types import SimpleNamespace
    from nonebot_plugin_onebot_luckperms.standalone import runtime, versions
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as jar:
        jar.writestr("extension.json", '{"class":"org.oblp.editorbridge.EditorBridgeExtension"}')
        for name in ("EditorBridgeExtension", "LpProfile", "BridgeServer"):
            jar.writestr("org/oblp/editorbridge/" + name + ".class", b"\xca\xfe\xba\xbe\x00\x00\x00\x41")
    raw = stream.getvalue()
    fresh = tmp_path / "editor-bridge-1.0.0-lp-5.5.999.jar"
    fresh.write_bytes(raw)
    manifest = tmp_path / "candidate.json"
    manifest.write_text(json.dumps({"bridge_sha256": hashlib.sha256(raw).hexdigest(), "bridge_size": len(raw),
        "source_sha256": ci.compatibility().test_bridge_helper().source_sha256()}))
    candidate_spec = SimpleNamespace(version="5.5.999")
    monkeypatch.setattr(ci, "validate_worker_candidate", lambda _: manifest)
    monkeypatch.setattr(ci, "read_candidate", lambda *a, **k: candidate_spec)
    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: pytest.fail("verified local candidate opened network"))
    runtime_resolver, live_resolver, original_loader = runtime.resolve_version, versions.resolve_version, runtime.ensure_bridge_resource
    original_picker = versions.bridge_source
    # Production borrows the newest reviewed bridge and degrades; the candidate
    # guard rejects that borrowed version, so without its own picker the runtime
    # silently started with no editor bridge at all.
    assert versions.bridge_source("5.5.999") == ("5.5.93", True)
    with pytest.raises(RuntimeError, match="synthetic owner failure"):
        with ci.activate_candidate(manifest, tmp_path, fresh):
            assert runtime.resolve_version("5.5.999") is candidate_spec
            assert versions.resolve_version("5.5.999") is candidate_spec
            assert runtime.bridge_source("5.5.999") == ("5.5.999", False)
            assert versions.bridge_source("5.5.999") == ("5.5.999", False)
            # A reviewed version still keeps its own exact bridge, never the candidate.
            assert runtime.bridge_source("5.5.93") == ("5.5.93", False)
            resource = await runtime.ensure_bridge_resource("5.5.999", tmp_path / "cache")
            assert resource.content == raw and resource.sha256 == hashlib.sha256(raw).hexdigest()
            assert resource.filename == "editor-bridge-lp-5.5.999.jar"
            assert not (tmp_path / "cache").exists()
            raise RuntimeError("synthetic owner failure")
    assert runtime.resolve_version is runtime_resolver and versions.resolve_version is live_resolver
    assert runtime.bridge_source is original_picker and versions.bridge_source is original_picker
    assert runtime.ensure_bridge_resource is original_loader
    with pytest.raises(ValueError):
        versions.resolve_version("5.5.999")
