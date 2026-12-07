"""Deterministic diagnostic transport/owner fixtures: no JVM or network acceptance."""
import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


managed = load("managed_diagnostic_runner", "scripts/test-managed.py")
gate = load("managed_diagnostic_gate", "scripts/test-required-integration.py")
official = load("managed_diagnostic_official", "tests/test_managed_official_integration.py")


class HealthSession:
    statuses = []
    requests = []
    version = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    def get(self, url, **kwargs):
        label = "bridge" if url == "http://127.0.0.1:2/health" else "rest"
        assert url == ("http://127.0.0.1:2/health" if label == "bridge" else "http://127.0.0.1:1/health")
        self.requests.append(label)
        if label == "bridge":
            status = 200
            raw = json.dumps({"healthy": True, "version": "2", "mode": "trust_realtime",
                              "luckPermsVersion": self.version, "profile": "lp-" + self.version}).encode()
            class Content:
                async def iter_chunked(self, size):
                    yield raw
            response = SimpleNamespace(status=status, content_type="application/json", content=Content())
        else:
            status = self.statuses.pop(0)
            # The fatal REST 500 body must not be read, even by the observer.
            response = SimpleNamespace(status=status, content_type="text/plain")
        class Request:
            async def __aenter__(self):
                return response

            async def __aexit__(self, *exc):
                pass
        return Request()


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_actual_root_startup_500_captures_unpublished_owner_and_preserves_primary(monkeypatch, tmp_path, cleanup_fails):
    import nonebot_plugin_onebot_luckperms as root
    from nonebot_plugin_onebot_luckperms.standalone import runtime, process
    from nonebot_plugin_onebot_luckperms.editor import sessions

    original_factory = root._create_startup_service
    original_process = runtime.ManagedJavaProcess
    monkeypatch.setattr(root, "plugin_config", root.plugin_config)
    monkeypatch.setattr(root, "_initialized", False)
    monkeypatch.setattr(root, "_service", None)
    monkeypatch.setattr(root, "_lifecycle_lock", asyncio.Lock())
    monkeypatch.setattr(root, "_cleanup_tasks", set())
    monkeypatch.setattr(root, "get_backend", lambda: None)
    monkeypatch.setattr(sessions, "get_editor_manager", lambda: None)
    version_check = AsyncMock(return_value=21)
    monkeypatch.setattr(process, "check_java_version", version_check)
    monkeypatch.setenv("OBLP_MANAGED_TEST_JAVA", "C:/Java With Spaces/java.exe")
    monkeypatch.setattr(managed, "warm_dependencies", lambda *args: None)
    monkeypatch.delenv("OBLP_MANAGED_TEST_CACHE", raising=False)
    # The plugin takes storage paths from localstore only. This fixture never
    # initialises NoneBot, so localstore cannot resolve a caller plugin; point
    # both directories at the temporary root instead.
    monkeypatch.setattr(root.localstore, "get_plugin_cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(root.localstore, "get_plugin_data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(runtime.aiohttp, "ClientSession", HealthSession)
    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", AsyncMock(side_effect=AssertionError("NO JVM")))
    HealthSession.statuses = [500]
    HealthSession.requests = []
    allocated = []
    async def fake_start(self, spec):
        HealthSession.version = spec.version
        allocated.append(self)
        self._rest_url, self._bridge_url = "http://127.0.0.1:1", "http://127.0.0.1:2"
        self._rest_key = self._bridge_key = "fake-private-key"
        # This fixture exercises the bridge health path, so an extension is installed.
        self.bridge_installed = True
        async def close(timeout=None):
            self._process.alive = False
            self._process.returncode = 1
            self._process.state = "closed"
            if cleanup_fails:
                raise PermissionError("do-not-export-private-cleanup-path")
        self._process = SimpleNamespace(alive=True, returncode=None, state="running", pid=31415, close=close)
        await self._wait_ready(spec.version)  # Original readiness/health: 500 is fatal, not retried.
    monkeypatch.setattr(runtime.ManagedStandalone, "_start", fake_start)
    # No socket connect: assert_closed sees URLs cleared by real owner cleanup.
    monkeypatch.setattr(managed.asyncio, "open_connection", AsyncMock(side_effect=AssertionError("NO NETWORK")))
    report = {"mode": "lifecycle", "status": "PASS"}
    with pytest.raises(runtime.ManagedStandaloneError, match="authentication/status"):
        await managed.real_cycle(root, tmp_path, "lifecycle", report, [])
    version_check.assert_awaited_once_with("C:/Java With Spaces/java.exe")
    assert len(allocated) == 1 and root._service is None and not root._initialized
    assert allocated[0].state == ("closing" if cleanup_fails else "closed")
    assert not allocated[0]._process.alive
    assert root._create_startup_service is original_factory
    assert runtime.ManagedJavaProcess is original_process
    assert report["stage"] == "startup" and report["cycles"][0]["stages"]["startup"] == "FAIL"
    diagnostic = report["cycles"][0]["diagnostic"]
    assert [(item["endpoint"], item["status"]) for item in diagnostic["health_observations"]] == [
        ("bridge", 200), ("rest", 500)]
    assert HealthSession.requests == ["bridge", "rest"]
    assert diagnostic["failure_class"] == "ManagedStandaloneError"
    assert diagnostic["fault"] == {"category": "http", "phase": "health", "source": "rest",
                                    "status": 500, "attempts": None, "requests": None}
    assert report["finally_all_owned_resources_closed"] == ("UNCONFIRMED" if cleanup_fails else "PASS")
    assert bool(report.get("cleanup_errors")) is cleanup_fails
    assert "do-not-export" not in json.dumps(managed.sanitize_managed_result(report))
    assert not HealthSession.statuses  # Exactly one fatal 500 attempt.


def failed_result():
    return {"mode": "lifecycle", "status": "FAIL", "stage": "startup",
            "error_type": "ManagedStandaloneError", "finally_all_owned_resources_closed": "PASS",
            "cycles": [{"stage": "startup", "status": "FAIL", "cleanup": "PASS",
                        "stages": {"startup": "FAIL", "cleanup": "PASS"},
                        "diagnostic": {"source": "JVM stream observation", "stdout": None, "stderr": None,
                                       "failure_stage": "STARTUP", "failure_class": "ManagedStandaloneError",
                                       "health_observations": [{"endpoint": "rest", "status": 500}]}}]}


def test_original_record_property_on_failure_reaches_required_json_without_longrepr(monkeypatch, tmp_path, capsys):
    raw = failed_result()
    raw.update(isolated_root="C:/secret-root", rest_key="opaque-known-key", reply_body="private-reply-body")
    raw["error_type"] = "SecretEncodedOpaqueException"
    monkeypatch.setattr(managed, "cache_home", lambda: tmp_path)
    monkeypatch.setattr(official.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1,
        stdout=managed.RESULT_PREFIX + json.dumps(raw)))
    properties = []
    with pytest.raises(AssertionError, match="Real managed acceptance failed"):
        official.run_worker(managed, "lifecycle", lambda key, value: properties.append((key, value)))
    checker = gate.ExactGate([gate.MANAGED[1]])
    class NoLongrepr:
        def __str__(self):
            raise AssertionError("must not inspect managed longrepr")
    checker.pytest_runtest_logreport(SimpleNamespace(nodeid=gate.MANAGED[1], when="call", failed=True,
        skipped=False, passed=False, user_properties=properties, longrepr=NoLongrepr()))
    captured = checker.managed_results[gate.MANAGED[1]]
    assert captured["stage"] == "startup" and captured["error_type"] == "UnexpectedError"
    assert captured["cycles"][0]["diagnostic"]["health_observations"] == [{"endpoint": "rest", "status": 500}]
    assert checker.failed and checker.infrastructure_failure
    assert checker.failure_evidence[0]["reason"] == "MANAGED_STARTUP_FAILURE"
    assert checker.owned_cleanup() == "PASS"  # Cleanup is confirmed independently of a failing call.
    emitted = capsys.readouterr().out + json.dumps(checker.managed_results)
    assert all(secret not in emitted for secret in ("secret-root", "opaque-known-key", "private-reply-body", "SecretEncodedOpaque"))


@pytest.mark.parametrize("raw", ["{", "[]", "null", "NaN", "x" * 65537,
    json.dumps({"mode": "lifecycle", "status": "PASS", "cycles": [{"stages": []}]}),
    json.dumps({"mode": "lifecycle", "status": "PASS", "cycles": [{"diagnostic": {"stdout": {"frames": 3}}}]}),
    json.dumps({"mode": "lifecycle", "status": "PASS", "error_type": ["private"]})],
    ids=["broken", "array", "null", "nan", "oversized", "bad-stages", "bad-frames", "bad-error-type"])
def test_bounded_invalid_metadata_is_explicit_failure(raw):
    value = managed.parse_managed_result(raw)
    assert value["status"] == "FAIL" and value["reasons"] == ["DIAGNOSTIC_INVALID"]


@pytest.mark.parametrize("raw", [
    '{"mode":"lifecycle","status":"FAIL","status":"PASS"}',
    '{"mode":"lifecycle","status":"PASS","cycles":[{"stage":"startup","stage":"cleanup"}]}',
    '"' + '\u4e2d' * 30000 + '"',
], ids=["duplicate-status", "duplicate-cycle-stage", "utf8-byte-limit"])
def test_duplicate_fields_and_utf8_byte_limit_fail_closed(raw):
    assert managed.parse_managed_result(raw)["reasons"] == ["DIAGNOSTIC_INVALID"]


def test_projection_preserves_all_original_acceptance_fields_and_rejects_secret_shapes():
    diag = managed.diagnostics_helper()
    sink = diag.StreamEvidence(["known-private"])
    sink.extend(b"java.lang.NullPointerException: known-private C:/private https://private\n")
    sink.extend(b"\tat org.oblp.editorbridge.BridgeServer.health(BridgeServer.java:2)\n")
    snapshot = sink.snapshot()
    snapshot.update(unknown_key="private-body", logging_signals=["NOP_LOGGER_ACTIVE", "known-private"])
    value = {"mode": "lifecycle", "status": "PASS", **dict.fromkeys(managed.PASS_FIELDS, "PASS"),
             "java_major": 21, "managed_jvm_launches": 2, "retained_root_cleanup_pending": 0,
             "finally_all_owned_resources_closed": "PASS", "isolated_root": "C:/private",
             "cycles": [{"diagnostic": {"stdout": snapshot, "stderr": None}}]}
    selected = managed.sanitize_managed_result(value)
    assert all(selected[field] == "PASS" for field in managed.PASS_FIELDS)
    assert selected["java_major"] == 21 and selected["managed_jvm_launches"] == 2
    stream = selected["cycles"][0]["diagnostic"]["stdout"]
    assert stream["recognized_classes"] == ["java.lang.NullPointerException"]
    assert stream["frames"][0]["line"] == 2 and stream["logging_signals"] == ["NOP_LOGGER_ACTIVE"]
    assert "private" not in json.dumps(selected)


@pytest.mark.parametrize("mode", ["lifecycle", "editor", "unknown"])
def test_managed_missing_properties_cannot_pass(mode):
    node = gate.MANAGED[("unknown", "lifecycle", "editor").index(mode)]
    checker = gate.ExactGate([node])
    checker.collected = {node}
    checker.pytest_runtest_logreport(SimpleNamespace(nodeid=node, when="call", passed=True, failed=False, skipped=False))
    session = SimpleNamespace(exitstatus=0)
    checker.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 1


def test_oversized_optional_numeric_is_dropped_without_masking_worker_failure():
    value = failed_result()
    value["startup_seconds"] = 10**400
    selected = managed.parse_managed_result(json.dumps(value))
    assert selected["status"] == "FAIL" and selected["stage"] == "startup"
    assert selected["error_type"] == "ManagedStandaloneError" and "startup_seconds" not in selected


@pytest.mark.parametrize("exitstatus", [2, 3, 4, 5])
def test_missing_evidence_preserves_nonzero_pytest_exitstatus(exitstatus):
    checker = gate.ExactGate([gate.MANAGED[1]])
    session = SimpleNamespace(exitstatus=exitstatus)
    checker.pytest_sessionfinish(session, exitstatus)
    assert session.exitstatus == exitstatus


def test_changed_properties_cannot_replace_failure_with_pass_and_repeated_identical_are_ok():
    node = gate.MANAGED[1]
    checker = gate.ExactGate([node])
    for status in ("FAIL", "FAIL", "PASS"):
        result = failed_result()
        result["status"] = status
        checker.pytest_runtest_logreport(SimpleNamespace(nodeid=node, when="teardown", passed=status == "PASS",
            failed=False, skipped=False, user_properties=[("managed_result", json.dumps(result))]))
    assert checker.managed_results[node]["reasons"] == ["DIAGNOSTIC_INVALID"] and checker.failed


def test_unknown_worker_never_inspects_transferred_bridge_metadata(monkeypatch, tmp_path):
    directory = tmp_path / "managed-unknown-fixture"
    directory.mkdir()
    monkeypatch.chdir(directory)
    monkeypatch.setenv("OBLP_MANAGED_INTEGRATION_ALLOW_WRITES", "1")
    monkeypatch.setenv("OBLP_MANAGED_WORKER_ROOT", str(directory))
    monkeypatch.setenv("OBLP_MANAGED_WORKER_TOKEN", "a" * 32)
    (directory / ".managed-test-owner").write_text("a" * 32)
    monkeypatch.setenv("OBLP_TEST_BRIDGE_ASSET_ROOT", "untrusted-missing-assets")
    monkeypatch.setattr(managed, "bootstrap", lambda directory: SimpleNamespace())
    monkeypatch.setattr(managed, "bridge_helper", lambda: pytest.fail("unknown mode must not inspect assets"))
    async def unknown(root, directory, report, spawns):
        report["unknown_version_before_download_java_directory_io"] = "PASS"
    monkeypatch.setattr(managed, "unknown_version", unknown)
    assert managed.worker("unknown") == 0


def public_blocked_result(status=429):
    reason = 'PUBLIC_RATE_LIMIT_429' if status == 429 else 'PUBLIC_SERVICE_UNAVAILABLE'
    return {'mode': 'editor', 'status': 'actualBlocked', 'stage': 'behavior',
            'blocked_stage': 'proposal_upload', 'error_type': 'PublicServiceBlocked',
            'http_status': status, 'public_warning': {'reason': reason, 'http_status': status},
            'finally_all_owned_resources_closed': 'PASS', 'retained_root_cleanup_pending': 0,
            'cleanup_errors': [], 'cycles': [{'stage': 'behavior', 'status': 'actualBlocked',
                'cleanup': 'PASS', 'stages': {'behavior': 'FAIL', 'cleanup': 'PASS'}}]}


@pytest.mark.parametrize('status', [429, 502, 503, 504])
def test_public_blocked_projection_preserves_typed_safe_warning_but_not_pass(status):
    raw = public_blocked_result(status)
    raw.update(reply_body='private-body', proposal='private-proposal', stderr='private-stderr')
    selected = managed.parse_managed_result(json.dumps(raw))
    assert selected['status'] == 'actualBlocked' and selected['error_type'] == 'PublicServiceBlocked'
    assert selected['public_warning'] == raw['public_warning']
    assert selected['cycles'][0]['stages']['behavior'] == 'FAIL'
    assert selected['cycles'][0]['cleanup'] == 'PASS'
    assert 'manual_apply_readback_replay' not in selected
    assert 'private' not in json.dumps(selected)
    assert managed.sanitize_managed_result(selected) == selected


@pytest.mark.parametrize('patch', [
    {'mode': 'unknown'}, {'mode': 'lifecycle'}, {'status': 'PASS'}, {'status': 'FAIL'},
    {'stage': 'apply'}, {'stage': 'cleanup'}, {'blocked_stage': 'apply'},
    {'blocked_stage': 'create_session_snapshot_upload'}, {'error_type': 'RuntimeError'},
    {'error_type': 'AssertionError'}, {'error_type': 'BridgeHTTPError'},
    {'http_status': 403}, {'http_status': 503}, {'http_status': True},
    {'finally_all_owned_resources_closed': 'UNCONFIRMED'},
    {'retained_root_cleanup_pending': 1}, {'retained_root_cleanup_pending': False},
    {'cleanup_errors': ['PermissionError']}, {'cleanup_errors': None},
    {'cycles': []}, {'cycles': [{'stage': 'behavior', 'status': 'actualBlocked',
                              'cleanup': 'UNCONFIRMED', 'stages': {'cleanup': 'FAIL'}}]},
    {'cycles': [{'stage': 'apply', 'status': 'actualBlocked',
                'cleanup': 'PASS', 'stages': {'cleanup': 'PASS'}}]},
    {'public_warning': None}, {'public_warning': []},
    {'public_warning': {'reason': 'PUBLIC_RATE_LIMIT_429'}},
    {'public_warning': {'reason': 'PUBLIC_RATE_LIMIT_429', 'http_status': 429, 'body': 'private'}},
    {'public_warning': {'reason': 'private-reason', 'http_status': 429}},
    {'public_warning': {'reason': 'PUBLIC_SERVICE_UNAVAILABLE', 'http_status': 429}},
    {'public_warning': {'reason': 'PUBLIC_SERVICE_UNAVAILABLE', 'http_status': 403}},
    {'public_warning': {'reason': 'PUBLIC_SERVICE_UNAVAILABLE', 'http_status': '503'}},
    {'public_warning': {'reason': 'PUBLIC_SERVICE_UNAVAILABLE', 'http_status': 503.0}},
    {'public_warning': {'reason': 'PUBLIC_RATE_LIMIT_429', 'http_status': True}},
    {'reasons': ['DIAGNOSTIC_INVALID']},
])
def test_public_warning_invalid_proof_is_explicit_diagnostic_failure_not_silent_drop(patch):
    raw = public_blocked_result()
    raw.update(patch)
    selected = managed.sanitize_managed_result(raw)
    assert selected == {'status': 'FAIL', 'error_type': 'InvalidManagedResult',
                        'reasons': ['DIAGNOSTIC_INVALID']}


@pytest.mark.parametrize('field', ['http_status', 'error_type', 'blocked_stage',
                                  'finally_all_owned_resources_closed',
                                  'retained_root_cleanup_pending', 'cycles', 'stage'])
def test_public_warning_requires_all_received_fields(field):
    raw = public_blocked_result()
    del raw[field]
    assert managed.sanitize_managed_result(raw)['reasons'] == ['DIAGNOSTIC_INVALID']


@pytest.mark.parametrize('status', [403, 503])
def test_plain_runtime_actual_block_without_typed_public_proof_cannot_downgrade(status):
    raw = public_blocked_result(status)
    raw.pop('public_warning')
    raw['error_type'] = 'RuntimeError'
    selected = managed.sanitize_managed_result(raw)
    assert selected['error_type'] == 'RuntimeError' and selected['status'] == 'actualBlocked'
    assert 'public_warning' not in selected
