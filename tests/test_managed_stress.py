"""Fake-owned orchestration tests only: never JVM/network/E2E acceptance."""
import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/stress-managed.py"
spec = importlib.util.spec_from_file_location("managed_stress", SCRIPT)
stress = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stress)


@pytest.mark.parametrize("flag,value", [("--duration", "0"), ("--duration", "61"), ("--concurrency", "0"),
    ("--concurrency", "33"), ("--max-requests", "0"), ("--max-requests", "5001"),
    ("--lifecycle-loops", "3"), ("--version", "latest-compatible"), ("--url", "https://example.invalid")])
def test_strict_inputs(flag, value):
    with pytest.raises(SystemExit):
        stress.parser().parse_args([flag, value])


def test_defaults_and_child_env(monkeypatch, tmp_path):
    args = stress.parser().parse_args([])
    assert (args.duration, args.concurrency, args.max_requests, args.lifecycle_loops, args.version) == (10, 4, 500, 1, "latest")
    monkeypatch.setenv("JAVA_TOOL_OPTIONS", "unsafe")
    monkeypatch.setenv("LUCKPERMS_REST_AUTH_KEYS", "secret")
    monkeypatch.setenv("OBLP_STRESS_ALLOW_WRITES", "1")
    monkeypatch.setenv("GH_TOKEN", "fake-download-only")
    env = stress.child_environment(tmp_path)
    assert env["JAVA_TOOL_OPTIONS"] == "-Xmx256m -XX:ActiveProcessorCount=2"
    assert "LUCKPERMS_REST_AUTH_KEYS" not in env
    assert env["GH_TOKEN"] == "fake-download-only"
    assert env["HOME"] == str(tmp_path) and env["OBLP_STRESS_ALLOW_WRITES"] == "1"


async def test_bounded_admission_pacing_no_unbounded_queue(monkeypatch):
    # Cooperative fake clock avoids Windows short-sleep rounding at deadline.
    clock = [100.0]
    real_sleep = asyncio.sleep
    async def sleep(delay):
        clock[0] += delay
        await real_sleep(0)
    monkeypatch.setattr(stress, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(stress, "asyncio", SimpleNamespace(
        sleep=sleep, Lock=asyncio.Lock, gather=asyncio.gather,
        wait_for=asyncio.wait_for, CancelledError=asyncio.CancelledError, TimeoutError=asyncio.TimeoutError))
    meter = stress.Meter(12)
    active = peak = 0
    async def request():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await real_sleep(0)
        active -= 1
    elapsed = await stress.pressure(meter, [("fake_health", request)], .06, 3, reserve=2)
    assert 1 <= meter.count == meter.success <= 10 and meter.errors == 0
    assert peak <= 3 and meter.peak_active <= 3 and elapsed >= .045
    summary = meter.summary(elapsed)
    assert summary["latency_ms"]["p99"] >= summary["latency_ms"]["p50"]


async def test_deadline_admits_nothing_and_reserve():
    meter = stress.Meter(2, time.monotonic() - 1)
    called = []
    await stress.pressure(meter, [("fake", lambda: called.append(1))], .01, 32, reserve=2)
    assert not called and meter.count == 0


@pytest.mark.parametrize("kind", ["429", "unknown", "transport"])
async def test_unknown_write_and_429_stop_without_retry(kind):
    meter = stress.Meter(100, time.monotonic() + 1)
    calls = []
    class RateLimit(Exception):
        status = 429
    async def operation():
        calls.append(1)
        if kind == "429":
            raise RateLimit()
        if kind == "transport":
            raise OSError()
        return {"status": "unknown"}
    with pytest.raises(Exception):
        await meter.call("fake_write", operation, write=True)
    with pytest.raises(stress.Stopped):
        await meter.call("fake_write", operation, write=True)
    assert len(calls) == 1 and meter.errors == 1 and meter.success == 0
    assert meter.stop_reason and meter.count == 1


@pytest.mark.parametrize("corrupt", [False, True, "startup", "slow_provision"])
async def test_permission_oracle_and_owned_cleanup_fake_only(monkeypatch, tmp_path, corrupt):
    from nonebot_plugin_onebot_luckperms.backend import client as clients
    from nonebot_plugin_onebot_luckperms.backend.models import PermissionDecision
    from nonebot_plugin_onebot_luckperms.editor import bridge as bridges
    from nonebot_plugin_onebot_luckperms.standalone import runtime
    nodes = {}
    owned = []
    offset = [100.0]
    real_sleep = asyncio.sleep
    async def sleep(delay):
        offset[0] += delay
        await real_sleep(0)
    monkeypatch.setattr(stress, "time", SimpleNamespace(monotonic=lambda: offset[0]))
    monkeypatch.setattr(stress, "asyncio", SimpleNamespace(
        sleep=sleep, Lock=asyncio.Lock, gather=asyncio.gather,
        wait_for=asyncio.wait_for, CancelledError=asyncio.CancelledError, TimeoutError=asyncio.TimeoutError))
    class FakeOwner:
        def __init__(self, *args, **kwargs):
            self.rest_url = self._rest_url = "http://127.0.0.1:1"
            self.bridge_url = self._bridge_url = "http://127.0.0.1:2"
            self.rest_api_key = self.bridge_key = "fake-private"
            self._process = SimpleNamespace(pid=None)
            owned.append(self)
        async def start(self):
            assert meter.started is None and meter.deadline is None
            if corrupt == "slow_provision":
                offset[0] += 10000  # Slow downloads cannot consume pressure time.
            if corrupt == "startup":
                raise runtime.ManagedStandaloneError("Managed data directory belongs to another version")
            return self
    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.closed = False
        async def start(self):
            pass
        async def close(self):
            self.closed = True
        async def create_user(self, subject, name):
            nodes[subject] = []
            return {"outcomes": ["CLEAN_INSERT"]}
        async def check(self, subject, key, options):
            matches = [node for node in nodes.get(subject, []) if node.key == key]
            return PermissionDecision("undefined" if not matches else "true" if matches[0].value else "false")
        async def add_nodes(self, kind, subject, added):
            nodes[subject].extend(added)
            return nodes[subject]
        async def remove_nodes(self, kind, subject, removed):
            nodes[subject] = [node for node in nodes[subject] if node not in removed]
        async def get_nodes(self, kind, subject):
            result = nodes.get(subject, [])
            return result + result if corrupt is True else result
    class FakeBridge(FakeClient):
        async def health(self):
            return {"healthy": True, "luckPermsVersion": "5.5.93"}
    async def prepare(directory, version, report):
        report["resolved_version"] = "5.5.93"
        return directory / "managed", directory / "cache"
    async def close(owner, urls):
        assert owner in owned and urls == (owner.rest_url, owner.bridge_url)
        owner.closed = True
    monkeypatch.setattr(stress, "prepare", prepare)
    monkeypatch.setattr(stress, "closed", close)
    monkeypatch.setattr(runtime, "ManagedStandalone", FakeOwner)
    monkeypatch.setattr(clients, "LuckPermsClient", FakeClient)
    monkeypatch.setattr(bridges, "EditorBridgeClient", FakeBridge)
    args = stress.parser().parse_args(['--version', '5.5.93'])
    args.duration = .02
    report = {}
    meter = stress.Meter(45)
    if corrupt == "startup":
        with pytest.raises(runtime.ManagedStandaloneError):
            await stress.cycle(args, tmp_path, report, meter)
        assert owned[0].closed and report["phase"] == "owner_start"
        assert report["primary_error_reason"] == "managed_version_marker_mismatch"
        assert report["finally_pid_reaped_ports_closed_lease_released"] == "PASS"
        return
    if corrupt is True:
        with pytest.raises(AssertionError):
            await stress.cycle(args, tmp_path, report, meter)
        assert owned[0].closed and "all_changed_nodes_final_oracle" not in report
        return
    await stress.cycle(args, tmp_path, report, meter)
    assert report["all_changed_nodes_final_oracle"] == "PASS"
    assert report["revocation_true_to_false"] == report["cross_subject_isolation"] == "PASS"
    assert owned[0].closed and meter.count <= 45 and meter.errors == 0
    assert meter.operations["bridge_health"] > 0
    assert not any("editor" in label for label in meter.operations)
    assert meter.started is None and meter.deadline is None
    assert 0 < meter.measured_seconds < 2
    if corrupt == "slow_provision":
        assert report["provisioning_seconds"] >= 10000
        assert 0 < report["pressure_seconds"] < 1
        assert meter.summary(meter.measured_seconds)["throughput_requests_per_second"] < 100000


def test_missing_authorization_fails_before_process(monkeypatch, tmp_path):
    monkeypatch.delenv("OBLP_STRESS_ALLOW_WRITES", raising=False)
    monkeypatch.setattr(stress.subprocess, "run", lambda *a, **k: pytest.fail("must not spawn"))
    report = tmp_path / "report.json"
    monkeypatch.setattr(stress.sys, "argv", [str(SCRIPT), "--report", str(report)])
    assert stress.main() == 1
    import json
    assert json.loads(report.read_text())["status"] == "FAIL"


@pytest.mark.parametrize("failure", ["spawn", "bad_json", "bad_status", "cleanup"])
def test_launcher_failures_still_report(monkeypatch, tmp_path, failure):
    import json
    monkeypatch.setenv("OBLP_STRESS_ALLOW_WRITES", "1")
    class FakeTemporary:
        name = str(tmp_path / "oblp-stress-fake")
        def __init__(self, *args, **kwargs):
            Path(self.name).mkdir()
        def cleanup(self):
            if failure == "cleanup":
                raise OSError("private detail")
    monkeypatch.setattr(stress.tempfile, "TemporaryDirectory", FakeTemporary)
    def run(*args, **kwargs):
        if failure == "spawn":
            raise OSError("secret detail")
        stdout = stress.PREFIX + ("{broken" if failure == "bad_json" else json.dumps({"status": "invalid" if failure == "bad_status" else "PASS"}))
        return SimpleNamespace(stdout=stdout, returncode=0)
    monkeypatch.setattr(stress.subprocess, "run", run)
    report = tmp_path / "report.json"
    monkeypatch.setattr(stress.sys, "argv", [str(SCRIPT), '--version', '5.5.93', "--report", str(report)])
    assert stress.main() == 1
    value = json.loads(report.read_text())
    assert value["status"] in {"FAIL", "INFRA_FAILURE"} and "detail" not in report.read_text()
    if failure == "cleanup":
        assert value["private_directory_cleanup"] == "FAIL"


def test_worker_refuses_unmarked_directory(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("OBLP_STRESS_ALLOW_WRITES", "1")
    monkeypatch.delenv("OBLP_STRESS_WORKER_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(stress, "bootstrap", lambda *a: pytest.fail("must not write/import"))
    assert stress.worker(stress.parser().parse_args([])) == 1
    assert '"error_type": "PermissionError"' in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


def test_safe_diagnostics_do_not_leak_remote_text():
    assert stress.safe_reason(RuntimeError("token-secret-private")) == "unclassified_local_failure"
    assert stress.safe_reason(RuntimeError("Bridge runtime version/profile mismatch")) == "bridge_health_profile_mismatch"
    assert stress.safe_reason(asyncio.TimeoutError()) == "timeout"


@pytest.mark.parametrize('channel', ['5.5.15', '5.5.93', 'latest'])
def test_actual_channel_inputs(channel):
    assert stress.parser().parse_args(['--version', channel]).version == channel


def test_candidate_paths_are_never_inherited(monkeypatch, tmp_path):
    for key in ('OBLP_STRESS_CANDIDATE', 'OBLP_STRESS_CANDIDATE_PREPARED',
                'OBLP_STRESS_CANDIDATE_BRIDGE', 'OBLP_STRESS_CANDIDATE_BRIDGE_SHA256', 'OBLP_CI_CANDIDATE_SHA256',
                'OBLP_CI_WORKER_ROOT', 'OBLP_CI_WORKER_TOKEN'):
        monkeypatch.setenv(key, 'untrusted-caller-input')
    env = stress.child_environment(tmp_path)
    assert not any('CANDIDATE' in key or 'CI_WORKER' in key for key in env)


def test_latest_parent_prepares_once_and_attests_manifest(monkeypatch, tmp_path):
    calls = []
    snapshot = SimpleNamespace(version='5.5.999')
    prepared = tmp_path / 'prepared'
    prepared.mkdir()
    (prepared / 'candidate.json').write_text('{"snapshot":{"version":"5.5.999"}}')
    fresh = tmp_path / 'fresh.jar'
    fresh.write_bytes(b'fake fixture only')
    def discover():
        calls.append('discover')
        return snapshot
    def prepare(cache, actual):
        assert actual is snapshot
        calls.append('prepare')
        return prepared, snapshot, {'snapshot': 'fixed'}
    def build(cache, output, version):
        assert cache == prepared and version == '5.5.999'
        calls.append('build')
        return fresh, {'sha256': 'fake'}
    monkeypatch.setattr(stress, 'candidate_helper', lambda: SimpleNamespace(
        discover_latest=discover, prepare_candidate=prepare, build_candidate=build))
    report = {}
    env = stress.prepare_latest_worker(tmp_path, report)
    assert calls == ['discover', 'prepare', 'build']
    assert report['resolved_version'] == '5.5.999' and report['channel'] == 'latest'
    manifest = Path(env['OBLP_STRESS_CANDIDATE'])
    assert manifest == tmp_path / 'candidate.json'
    assert manifest.read_bytes() == (prepared / 'candidate.json').read_bytes()
    assert env['OBLP_CI_CANDIDATE_SHA256'] == stress.hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert env['OBLP_STRESS_CANDIDATE_BRIDGE_SHA256'] == stress.hashlib.sha256(fresh.read_bytes()).hexdigest()


async def test_latest_prepare_uses_fixed_candidate_not_production_latest(monkeypatch, tmp_path):
    import json
    from nonebot_plugin_onebot_luckperms.standalone import versions, cache
    candidate = versions.resolve_version('5.5.93')
    prepared = tmp_path / 'prepared'
    (prepared / 'artifacts').mkdir(parents=True)
    (prepared / 'libs').mkdir()
    (prepared / 'libs' / 'fixture.jar').write_bytes(b'fake fixture')
    manifest = tmp_path / 'candidate.json'
    manifest.write_text(json.dumps({'snapshot': {'version': candidate.version}}))
    for pin in (candidate.standalone, candidate.rest):
        (prepared / 'artifacts' / (pin.sha256 + '.jar')).write_bytes(b'fake fixture')
    monkeypatch.setenv('OBLP_STRESS_CANDIDATE', str(manifest))
    monkeypatch.setenv('OBLP_STRESS_CANDIDATE_PREPARED', str(prepared))
    monkeypatch.setattr(versions, 'resolve_version', lambda selected: pytest.fail('production resolver must not be called'))
    reads = []
    def read(path, source, live):
        reads.append((path, source, live))
        return candidate
    monkeypatch.setattr(stress, 'candidate_helper', lambda: SimpleNamespace(read_candidate=read))
    async def verify(*args):
        return True  # fake bytes only; real candidate reader owns pin verification
    monkeypatch.setattr(cache, 'verify_cached_artifact', verify)
    root = tmp_path / 'cycle'
    root.mkdir()
    report = {}
    data, private_cache = await stress.prepare(root, 'latest', report)
    assert reads == [(str(manifest), prepared, True)]
    assert report['resolved_version'] == candidate.version and report['channel'] == 'latest'
    assert (data / '.managed-version').read_text() == candidate.version
    assert len(list(private_cache.iterdir())) == 2


def test_latest_worker_activates_shared_candidate_only_after_private_validation(monkeypatch, tmp_path):
    from contextlib import contextmanager
    root = tmp_path / 'oblp-stress' / 'ci-runtime-oblp-stress-fixture'
    root.mkdir(parents=True)
    token = 'a' * 32
    (root / '.oblp-stress-worker').write_text(token)
    monkeypatch.chdir(root)
    monkeypatch.setenv('OBLP_STRESS_ALLOW_WRITES', '1')
    monkeypatch.setenv('OBLP_STRESS_WORKER_TOKEN', token)
    for key, value in {'OBLP_STRESS_CANDIDATE': 'manifest',
                       'OBLP_STRESS_CANDIDATE_PREPARED': 'prepared',
                       'OBLP_STRESS_CANDIDATE_BRIDGE': 'bridge'}.items():
        monkeypatch.setenv(key, value)
    fresh = root / 'fresh.jar'
    fresh.write_bytes(b'fake fixture')
    monkeypatch.setenv('OBLP_STRESS_CANDIDATE_BRIDGE', str(fresh))
    monkeypatch.setenv('OBLP_STRESS_CANDIDATE_BRIDGE_SHA256', stress.hashlib.sha256(fresh.read_bytes()).hexdigest())
    calls = []
    monkeypatch.setattr(stress, 'bootstrap', lambda directory: calls.append('bootstrap'))
    @contextmanager
    def activate(manifest, prepared, bridge):
        assert (manifest, prepared, bridge) == ('manifest', 'prepared', str(fresh))
        calls.append('activate')
        yield SimpleNamespace(version='5.5.999')
        calls.append('restore')
    async def cycle(args, directory, report, meter):
        calls.append('cycle')
        report['resolved_version'] = '5.5.999'
    monkeypatch.setattr(stress, 'candidate_helper', lambda: SimpleNamespace(activate_candidate=activate))
    monkeypatch.setattr(stress, 'cycle', cycle)
    assert stress.worker(stress.parser().parse_args(['--version', 'latest'])) == 0
    assert calls == ['bootstrap', 'activate', 'cycle', 'restore']


def test_latest_compile_failure_reports_fail_without_spawning(monkeypatch, tmp_path):
    import json
    monkeypatch.setenv('OBLP_STRESS_ALLOW_WRITES', '1')
    class Temporary:
        name = str(tmp_path / 'ci-runtime-oblp-stress-fixture')
        def __init__(self, **kwargs):
            assert kwargs['prefix'] == 'ci-runtime-oblp-stress-'
            Path(self.name).mkdir()
        def cleanup(self):
            pass
    monkeypatch.setattr(stress.tempfile, 'TemporaryDirectory', Temporary)
    def failed(directory, report):
        report.update(candidate_stage='COMPILE', channel='latest')
        raise ValueError('untrusted compiler detail')
    monkeypatch.setattr(stress, 'prepare_latest_worker', failed)
    monkeypatch.setattr(stress.subprocess, 'run', lambda *a, **k: pytest.fail('no spawn on compile failure'))
    report = tmp_path / 'report.json'
    monkeypatch.setattr(stress.sys, 'argv', [str(SCRIPT), '--version', 'latest', '--report', str(report)])
    assert stress.main() == 1
    result = json.loads(report.read_text())
    assert result['status'] == 'FAIL' and result['candidate_stage'] == 'COMPILE'
    assert result['private_directory_cleanup'] == 'PASS'
    assert 'untrusted' not in report.read_text()


@pytest.mark.parametrize('stage,expected', [('ABI', 'ABI'), ('COMPILE', 'COMPILE'),
                                           (None, 'COMPILE'), ('untrusted', 'COMPILE')])
def test_shared_build_failure_stage_does_not_spawn(monkeypatch, tmp_path, stage, expected):
    import json
    monkeypatch.setenv('OBLP_STRESS_ALLOW_WRITES', '1')
    class Temporary:
        name = str(tmp_path / 'ci-runtime-oblp-stress-stage')
        def __init__(self, **kwargs):
            Path(self.name).mkdir()
        def cleanup(self):
            pass
    class BuildFailure(RuntimeError):
        pass
    def build(*args):
        error = BuildFailure('OBLP_CI_STAGE=ABI untrusted exception text')
        if stage is not None:
            error.stage = stage
        raise error
    snapshot = SimpleNamespace(version='5.5.999')
    monkeypatch.setattr(stress.tempfile, 'TemporaryDirectory', Temporary)
    monkeypatch.setattr(stress, 'candidate_helper', lambda: SimpleNamespace(
        discover_latest=lambda: snapshot,
        prepare_candidate=lambda *a: (tmp_path / 'prepared', snapshot, {}),
        build_candidate=build))
    monkeypatch.setattr(stress.subprocess, 'run', lambda *a, **k: pytest.fail('must not spawn after build failure'))
    report = tmp_path / 'report.json'
    monkeypatch.setattr(stress.sys, 'argv', [str(SCRIPT), '--version', 'latest', '--report', str(report)])
    assert stress.main() == 1
    result = json.loads(report.read_text())
    assert result['status'] == 'FAIL' and result['candidate_stage'] == expected
    assert result['resolved_version'] == '5.5.999'
    assert result['private_directory_cleanup'] == 'PASS'
    assert 'untrusted' not in report.read_text()


async def test_readiness_observation_preserves_authentication_and_failure(monkeypatch, tmp_path):
    from nonebot_plugin_onebot_luckperms.standalone import runtime
    calls = []
    report = {}
    class Response:
        status = 401
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            calls.append('response_closed')
    class Session:
        def get(self, url, **kwargs):
            assert url == 'http://127.0.0.1:1/health'
            assert kwargs == {'headers': {'Authorization': 'Bearer fixture-secret'}, 'allow_redirects': False}
            calls.append('existing_request')
            return Response()
    class FakeOwner:
        _health = runtime.ManagedStandalone._health
        def __init__(self, *a, **k):
            self._rest_url = 'http://127.0.0.1:1'
            self._bridge_url = 'http://127.0.0.1:2'
            self._process = None
        async def start(self):
            return await self._health(Session(), self._rest_url, 'fixture-secret')
    async def prepare(directory, version, item):
        item['resolved_version'] = '5.5.93'
        return directory / 'data', directory / 'cache'
    async def closed(owner, urls):
        calls.append('owner_closed')
    monkeypatch.setattr(runtime, 'ManagedStandalone', FakeOwner)
    monkeypatch.setattr(stress, 'prepare', prepare)
    monkeypatch.setattr(stress, 'closed', closed)
    with pytest.raises(runtime.ManagedStandaloneError, match='Managed health authentication/status failed'):
        await stress.cycle(stress.parser().parse_args(['--version', '5.5.93']), tmp_path,
                           report, stress.Meter(100, time.monotonic() + 10))
    assert report['health_observations'] == [{'endpoint': 'rest', 'status': 401}]
    assert calls == ['existing_request', 'response_closed', 'owner_closed']
    assert 'fixture-secret' not in str(report) and 'http://' not in str(report)


def test_unknown_platform_resource_not_fabricated():
    assert stress.process_resources(-99999) == {"source": "not_available", "peak_rss_kib": None, "cpu": "not_available"}


async def test_pressure_five_seconds_is_independent_of_slow_preparation(monkeypatch):
    clock = [0.0]
    timeouts = []
    async def sleep(delay):
        clock[0] += delay
    async def wait_for(operation, timeout):
        timeouts.append(timeout)
        return await operation
    monkeypatch.setattr(stress, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(stress, "asyncio", SimpleNamespace(
        sleep=sleep, wait_for=wait_for, Lock=asyncio.Lock, gather=asyncio.gather,
        CancelledError=asyncio.CancelledError))
    meter = stress.Meter(100)
    clock[0] = 10000  # Provisioning never arms a pressure deadline or stats clock.
    assert meter.deadline is None and meter.started is None and meter.measured_seconds == 0
    meter.start()  # Owner ready.
    calls = []
    async def operation():
        calls.append(clock[0])
        clock[0] += .1
    elapsed = await stress.pressure(meter, [("fake_health", operation)], 5, 1, reserve=0)
    meter.stop()
    assert calls and max(calls) < 10005 and 5 <= elapsed <= 5.1
    assert all(0 < timeout <= 5 for timeout in timeouts)
    assert timeouts[0] == 5
    assert meter.deadline is None and meter.started is None
    assert 5 <= meter.measured_seconds <= 5.1
    assert meter.summary(meter.measured_seconds)["throughput_requests_per_second"] == round(len(calls) / elapsed, 3)


async def test_non_pressure_correctness_request_stays_five_second_bounded(monkeypatch):
    recorded = []
    async def wait_for(operation, timeout):
        recorded.append(timeout)
        return await operation
    monkeypatch.setattr(stress, "asyncio", SimpleNamespace(wait_for=wait_for, CancelledError=asyncio.CancelledError))
    async def operation():
        return "fake result"
    meter = stress.Meter(2)
    assert await meter.call("fake_oracle", operation) == "fake result"
    assert recorded == [5] and meter.deadline is None
