"""Offline governance tests; no JVM, owned service or public traffic."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import socket

import pytest

SPEC = importlib.util.spec_from_file_location("required_gate", Path(__file__).resolve().parents[1] / "scripts/test-required-integration.py")
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


def test_exact_scope_and_reviewed_public_reservations():
    local, cost = gate.plan("local", 0)
    assert sum(len(nodes) for _, nodes in local) == 10 and cost == 0
    full, cost = gate.plan("full")
    assert sum(len(nodes) for _, nodes in full) == 29 and cost == 38
    assert gate.plan("editor-core")[1] == 12
    assert gate.plan("editor-safety")[1] == 21
    assert gate.plan("editor-security")[1] == 5


@pytest.mark.parametrize("budget", [-1, 49, 37])
def test_budget_refuses_before_runtime(budget):
    with pytest.raises(ValueError):
        gate.plan("full", budget)


def test_no_implicit_authorization_or_public_permission():
    with pytest.raises(ValueError):
        gate.authorize("local", {})
    gate.authorize("local", {"OBLP_REQUIRED_LOCAL_ALLOW_WRITES": "1"})
    with pytest.raises(ValueError):
        gate.authorize("full", {"OBLP_REQUIRED_LOCAL_ALLOW_WRITES": "1"})
    gate.authorize("full", {"OBLP_REQUIRED_LOCAL_ALLOW_WRITES": "1", "OBLP_REQUIRED_PUBLIC_ALLOW_WRITES": "1"})


@pytest.mark.parametrize("status", ["skipped", "failed", "xfail", "missing"])
def test_skip_failure_xfail_and_missing_call_are_never_green(status):
    checker = gate.ExactGate(["test_a"])
    checker.collected = {"test_a"}
    report = SimpleNamespace(nodeid="test_a", when="call", passed=status == "xfail",
                             failed=status == "failed", skipped=status == "skipped")
    if status == "xfail":
        report.wasxfail = "reason"
    if status != "missing":
        checker.pytest_runtest_logreport(report)
    session = SimpleNamespace(exitstatus=0)
    checker.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 1


def test_exact_pass_and_teardown_failure():
    checker = gate.ExactGate(["test_a"])
    checker.collected = {"test_a"}
    checker.pytest_runtest_logreport(SimpleNamespace(nodeid="test_a", when="call", passed=True, failed=False, skipped=False))
    session = SimpleNamespace(exitstatus=0)
    checker.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 0
    checker.pytest_runtest_logreport(SimpleNamespace(nodeid="test_a", when="teardown", passed=False, failed=True, skipped=False))
    checker.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 1


@pytest.mark.parametrize("marker", ["HTTP 429", "HTTP 503", "HTTP 401", "actualBlocked"])
def test_infrastructure_failure_is_failure_not_skip(marker):
    checker = gate.ExactGate(["test_a"])
    checker.pytest_runtest_logreport(SimpleNamespace(nodeid="test_a", when="call", passed=False,
        failed=True, skipped=False, longrepr=marker))
    assert checker.failed and checker.infrastructure_failure


def test_collection_empty_duplicate_or_wrong_selector_fails():
    for nodes in ([], ["wrong"], ["test_a", "test_a"]):
        checker = gate.ExactGate(["test_a"])
        with pytest.raises(pytest.exit.Exception):
            checker.pytest_collection_finish(SimpleNamespace(items=[SimpleNamespace(nodeid=n) for n in nodes]))


def test_private_cwd_is_restored_and_call_evidence_retained(monkeypatch, tmp_path):
    import asyncio
    import os
    previous = Path.cwd()
    original_env = dict(os.environ)
    h = gate.helper()
    monkeypatch.setattr(h, "cache_home", lambda: tmp_path)
    monkeypatch.setattr(h, "bootstrap", lambda directory: None)
    monkeypatch.setattr(gate, "helper", lambda: h)
    async def phase(directory, kind, nodes, collect):
        assert Path.cwd().is_relative_to(tmp_path)
        return {"status": "PASS", "passed": list(nodes), "owned_cleanup": "PASS"}
    monkeypatch.setattr(gate, "phase", phase)
    try:
        report = asyncio.run(gate.execute("local", 0))
        assert report["status"] == "PASS" and len(report["passed"]) == 10
        assert Path.cwd() == previous
    finally:
        os.environ.clear()
        os.environ.update(original_env)
        os.chdir(previous)


def test_directory_cleanup_failure_preserves_passed_calls(monkeypatch, tmp_path):
    import asyncio
    import tempfile
    previous_env = dict(__import__("os").environ)
    h = gate.helper()
    monkeypatch.setattr(h, "cache_home", lambda: tmp_path)
    monkeypatch.setattr(h, "bootstrap", lambda directory: None)
    monkeypatch.setattr(gate, "helper", lambda: h)
    async def phase(directory, kind, nodes, collect):
        return {"status": "PASS", "passed": list(nodes), "owned_cleanup": "PASS"}
    monkeypatch.setattr(gate, "phase", phase)
    def denied(self):
        raise PermissionError("injected cleanup denial")
    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", denied)
    report = asyncio.run(gate.execute("local", 0))
    assert report["status"] == "INFRA_FAILURE"
    assert len(report["passed"]) == 10
    assert report["private_directory_cleanup"] == "UNCONFIRMED"
    assert dict(__import__("os").environ) == previous_env


def test_managed_worker_rejects_unowned_root_before_bootstrap(monkeypatch, tmp_path):
    h = gate.helper()
    monkeypatch.setenv("OBLP_MANAGED_INTEGRATION_ALLOW_WRITES", "1")
    monkeypatch.delenv("OBLP_MANAGED_WORKER_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(h, "bootstrap", lambda directory: pytest.fail("bootstrap must not run"))
    with pytest.raises(AssertionError, match="explicit parent-owned"):
        h.worker("unknown")


def test_managed_parent_marker_survives_rehomed_posix_cache(monkeypatch, tmp_path):
    h = gate.helper()
    directory = tmp_path / "managed-worker-example"
    directory.mkdir()
    env = h.child_environment(directory)
    assert env["OBLP_MANAGED_WORKER_ROOT"] == str(directory.resolve())
    assert (directory / ".managed-test-owner").read_text("ascii") == env["OBLP_MANAGED_WORKER_TOKEN"]
    monkeypatch.chdir(directory)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("OBLP_MANAGED_INTEGRATION_ALLOW_WRITES", "1")
    # Proof of validation independent of platform cache_home and before any JVM.
    def reached_bootstrap(directory):
        raise LookupError("validated private root")
    monkeypatch.setattr(h, "bootstrap", reached_bootstrap)
    monkeypatch.setattr(h, "cache_home", lambda: directory / ".cache" / "oblp-tests")
    with pytest.raises(LookupError, match="validated private root"):
        h.worker("unknown")


def test_managed_report_property_reaches_required_worker_result_on_failure(monkeypatch, capsys):
    import json
    h = gate.helper()
    monkeypatch.setattr(h, "bootstrap", lambda directory: None)
    monkeypatch.setattr(gate, "helper", lambda: h)
    monkeypatch.setattr(gate, "install_public_pacing", lambda: {"retry_attempts": 0})
    node = gate.MANAGED[1]
    result = {"mode": "lifecycle", "status": "FAIL", "stage": "startup", "error_type": "ManagedStandaloneError",
              "finally_all_owned_resources_closed": "PASS", "isolated_root": "private-root",
              "cycles": [{"diagnostic": {"stdout": None, "stderr": None,
                  "health_observations": [{"endpoint": "rest", "status": 500}]}}]}
    def main(arguments, plugins):
        checker = plugins[0]
        checker.collected = {node}
        checker.pytest_runtest_logreport(SimpleNamespace(nodeid=node, when="call", failed=True, passed=False,
            skipped=False, user_properties=[("managed_result", json.dumps(result))]))
        return 1
    monkeypatch.setattr(pytest, "main", main)
    assert gate.pytest_worker([node]) == 1
    output = capsys.readouterr().out
    structured = json.loads(output.split(gate.PREFIX)[1])
    assert structured["status"] == "INFRA_FAILURE" and structured["passed"] == []
    assert structured["owned_cleanup"] == "PASS"
    assert structured["managed_results"][node]["stage"] == "startup"
    assert structured["managed_results"][node]["cycles"][0]["diagnostic"]["health_observations"][0]["status"] == 500
    assert "private-root" not in output


@pytest.mark.parametrize("reuse", [False, True])
def test_collision_refuses_external_listener_without_touching_it(reuse):
    with socket.socket() as listener:
        if reuse and __import__("os").name == "posix":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", 18080))
        except OSError:
            # An existing external socket is also sufficient collision evidence.
            with pytest.raises(OSError):
                gate.fixed_ports()
            return
        listener.listen()
        with pytest.raises(OSError) as caught:
            gate.fixed_ports()
        assert caught.value.oblp_port_endpoint == "rest"
        assert listener.fileno() >= 0


@pytest.mark.asyncio
@pytest.mark.parametrize("port_failure", [False, True])
async def test_phase_provision_failure_preserves_safe_operation_and_errno(monkeypatch, tmp_path, port_failure):
    import errno
    from contextlib import nullcontext
    from unittest.mock import AsyncMock
    from nonebot_plugin_onebot_luckperms.standalone import runtime
    from nonebot_plugin_onebot_luckperms.faults import Fault
    error = OSError(errno.EADDRINUSE, "private-path token=secret")
    if port_failure:
        error.oblp_port_endpoint = "bridge"
    class Owner:
        completed_steps = ("download", "java_probe", "private-path token=secret")
        _phase = "validate"
        fault = None
        _rest_url = _bridge_url = None
        _process = None
        async def start(self):
            self._phase = "validate"
            self.fault = Fault("filesystem", "validate", "lifecycle")
            raise error
        async def close(self): pass
    owner = Owner()
    h = gate.helper()
    monkeypatch.setattr(gate, "helper", lambda: h)
    monkeypatch.setattr(gate, "child_environment", lambda directory: {})
    monkeypatch.setattr(h, "warm_dependencies", lambda *args: None)
    monkeypatch.setattr(h.bridge_helper(), "activate", lambda *args: nullcontext())
    monkeypatch.setattr(h.diagnostics_helper(), "observed_standalone_class", lambda *args: lambda *a, **kw: owner)
    monkeypatch.setattr(h, "assert_closed", AsyncMock())
    monkeypatch.delenv("OBLP_MANAGED_TEST_CACHE", raising=False)
    original = runtime._ports
    result = await gate.phase(tmp_path, "core", [])
    assert result["status"] == "INFRA_FAILURE" and result["passed"] == []
    assert result["errno"] == errno.EADDRINUSE
    assert result["operation"] == ("port_reservation" if port_failure else "validate")
    if port_failure:
        assert result["endpoint"] == "bridge"
    assert result["completed_steps"] == ["download", "java_probe"]
    assert result["startup_diagnostic"]["fault"]["phase"] == "validate"
    assert result["owned_cleanup"] == "NOT_STARTED"
    assert "secret" not in str(result) and "private-path" not in str(result)
    assert runtime._ports is original


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_reservations_reuse_only_closed_posix_connections(monkeypatch, platform):
    calls = []
    class Reservation:
        def __enter__(self): return self
        def __exit__(self, *args): calls.append("close")
        def setsockopt(self, level, option, value):
            calls.append((level, option, value))
        def bind(self, address): calls.append(address)
    monkeypatch.setattr(gate, "os", SimpleNamespace(name=platform))
    monkeypatch.setattr(gate, "socket", SimpleNamespace(
        socket=Reservation, SOL_SOCKET=socket.SOL_SOCKET, SO_REUSEADDR=socket.SO_REUSEADDR))
    assert gate.fixed_ports() == (18080, 18081)
    options = [item for item in calls if isinstance(item, tuple) and len(item) == 3]
    assert options == ([(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)] * 2 if platform == "posix" else [])
    assert ("127.0.0.1", 18080) in calls and ("127.0.0.1", 18081) in calls
    assert calls.count("close") == 2


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX TCP TIME_WAIT rebinding")
def test_closed_owned_tcp_connection_can_be_reserved_again():
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        address = listener.getsockname()
        with socket.socket() as client:
            client.connect(address)
            accepted, _ = listener.accept()
            accepted.shutdown(socket.SHUT_WR)
            accepted.close()
            assert client.recv(1) == b""
    with socket.socket() as reservation:
        with pytest.raises(OSError):
            reservation.bind(address)
    with socket.socket() as reservation:
        reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        reservation.bind(address)


def test_bridge_receipt_forwarded_only_from_current_marked_parent(monkeypatch, tmp_path):
    h = gate.helper()
    bridge = h.bridge_helper()
    directory = tmp_path / "managed-parent"
    directory.mkdir()
    token = "a" * 32
    (directory / ".managed-test-owner").write_text(token)
    monkeypatch.chdir(directory)
    monkeypatch.setenv("OBLP_MANAGED_WORKER_ROOT", str(directory))
    monkeypatch.setenv("OBLP_MANAGED_WORKER_TOKEN", token)
    for key, value in zip(bridge.ENV_KEYS, ("missing-test-assets", "b" * 64, "c" * 64)):
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LUCKPERMS_REST_AUTH_KEYS", "must-not-inherit")
    child = directory / "child"
    child.mkdir()
    env = h.child_environment(child)
    assert all(env[key] == __import__("os").environ[key] for key in bridge.ENV_KEYS)
    assert "LUCKPERMS_REST_AUTH_KEYS" not in env
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="current private parent"):
        h.child_environment(child)


@pytest.mark.parametrize("provided", [None, {}])
def test_download_token_is_inherited_without_adopting_external_bridge(monkeypatch, tmp_path, provided):
    h = gate.helper()
    monkeypatch.setenv("GH_TOKEN", "fake-download-only")
    monkeypatch.setenv("LUCKPERMS_REST_AUTH_KEYS", "must-not-inherit")
    for key in h.bridge_helper().ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    if provided is not None:
        monkeypatch.setenv(h.bridge_helper().ENV_KEYS[0], "untrusted-missing-assets")
    env = h.child_environment(tmp_path, bridge_env=provided)
    assert env["GH_TOKEN"] == "fake-download-only"
    assert "LUCKPERMS_REST_AUTH_KEYS" not in env
    assert not any(key in env for key in h.bridge_helper().ENV_KEYS)
