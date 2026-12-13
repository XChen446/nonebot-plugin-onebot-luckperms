"""Offline typed warning policy: no public network, JVM or production config."""
import asyncio
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import warnings

import pytest

from tests.official.harness import PublicServiceBlocked

SPEC = importlib.util.spec_from_file_location("public_required_gate", Path(__file__).resolve().parents[1] / "scripts/test-required-integration.py")
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)
PUBLIC_NODE = next(iter(gate.CORE))


def phase_result(nodes, blocked=None, status=429):
    claim = gate.public_warning_entry(blocked, PublicServiceBlocked(status).evidence) if blocked else None
    return {"status": "WARN" if blocked else "PASS", "expected_nodes": list(nodes),
            "collected": list(nodes), "passed": [] if blocked else list(nodes),
            "public_warnings": [claim] if claim else [], "unverified": [blocked] if blocked else [],
            "not_run": [n for n in nodes if n != blocked] if blocked else [],
            "failures": [], "owned_cleanup": "PASS", "collection_only": False,
            "managed_results": {}}


def warning_result(scope="full", status=429):
    planned = gate.plan(scope)[0]
    phases = []
    for _, nodes in planned:
        blocked = next((n for n in nodes if gate.COSTS[n] > 0), None)
        phases.append(phase_result(nodes, blocked, status))
        if blocked:
            break
    expected = [n for _, nodes in planned for n in nodes]
    passed = [n for p in phases for n in p["passed"]]
    blocked = phases[-1]["unverified"]
    return {"status": "WARN", "scope": "FULL_EDITOR_E2E" if scope == "full" else scope.upper(),
            "expected_nodes": expected, "passed": passed, "unverified": blocked,
            "not_run": [n for n in expected if n not in passed + blocked],
            "public_warnings": phases[-1]["public_warnings"], "failures": [],
            "phases": phases, "private_directory_cleanup": "PASS", "collection_only": False,
            "verified_complete": False}


def managed_result(status=429):
    return {"mode": "editor", "status": "actualBlocked", "stage": "behavior",
            "blocked_stage": "proposal_upload", "error_type": "PublicServiceBlocked",
            "http_status": status, "public_warning": PublicServiceBlocked(status).evidence,
            "finally_all_owned_resources_closed": "PASS", "cleanup_errors": [],
            "retained_root_cleanup_pending": 0,
            "cycles": [{"status": "actualBlocked", "stage": "behavior", "cleanup": "PASS",
                        "stages": {"provision": "PASS", "startup": "PASS", "behavior": "FAIL",
                                   "cleanup": "PASS", "shutdown": "NOT_RUN", "restart": "NOT_RUN"}}]}


def call_report(node=PUBLIC_NODE, when="call", **kwargs):
    return SimpleNamespace(nodeid=node, when=when, passed=False, failed=True, skipped=False,
                           user_properties=[], **kwargs)


def typed_report(checker, status=429, node=PUBLIC_NODE, when="call", error=None):
    report = call_report(node, when)
    hook = checker.pytest_runtest_makereport(SimpleNamespace(nodeid=node),
        SimpleNamespace(when=when, excinfo=SimpleNamespace(value=error or PublicServiceBlocked(status))))
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(get_result=lambda: report))
    return report


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_typed_call_stays_failed_and_only_call_is_unverified(status):
    checker = gate.ExactGate([PUBLIC_NODE])
    checker.collected = {PUBLIC_NODE}
    report = typed_report(checker, status)
    assert report.failed and not report.passed
    assert report.user_properties == [("public_service_warning", PublicServiceBlocked(status).evidence)]
    checker.pytest_runtest_logreport(report)
    assert not checker.failed and not checker.infrastructure_failure
    assert checker.passed == set() and checker.unverified == {PUBLIC_NODE}
    assert checker.failure_evidence == []
    session = SimpleNamespace(exitstatus=0)
    checker.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 1  # pytest never sees an artificial PASS


@pytest.mark.parametrize("node,when,error", [
    ("test_a", "call", PublicServiceBlocked(429)),
    (gate.REST[0], "call", PublicServiceBlocked(503)),
    (next(n for n, cost in gate.SAFETY.items() if cost == 0), "call", PublicServiceBlocked(429)),
    (PUBLIC_NODE, "setup", PublicServiceBlocked(429)),
    (PUBLIC_NODE, "teardown", PublicServiceBlocked(429)),
    (PUBLIC_NODE, "call", AssertionError("HTTP 429")),
    (PUBLIC_NODE, "call", RuntimeError("HTTP 503")),
    (PUBLIC_NODE, "call", TimeoutError("HTTP 429")),
])
def test_wrong_node_phase_or_raw_error_is_never_typed_warning(node, when, error):
    checker = gate.ExactGate([node])
    report = typed_report(checker, node=node, when=when, error=error)
    checker.pytest_runtest_logreport(report)
    assert checker.failed and checker.public_warnings == [] and not report.user_properties


def test_property_without_hook_exception_proof_is_hard_failure():
    checker = gate.ExactGate([PUBLIC_NODE])
    report = call_report()
    report.user_properties = [("public_service_warning", PublicServiceBlocked(429).evidence)]
    checker.pytest_runtest_logreport(report)
    assert checker.failed and not checker.public_warnings


def test_typed_warning_then_teardown_failure_retains_both_evidence():
    checker = gate.ExactGate([PUBLIC_NODE])
    checker.pytest_runtest_logreport(typed_report(checker))
    checker.pytest_runtest_logreport(call_report(when="teardown"))
    assert checker.failed and checker.unverified == {PUBLIC_NODE} and checker.failure_evidence
    assert checker.passed == set()


def test_real_pytest_worker_runs_every_case_and_reports_all(monkeypatch, tmp_path, capsys):
    h = gate.helper()
    monkeypatch.setattr(h, "bootstrap", lambda directory: None)
    monkeypatch.setattr(gate, "helper", lambda: h)
    monkeypatch.setattr(gate, "install_public_pacing", lambda: {"retry_attempts": 0})
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")  # same isolated worker environment
    first = tmp_path / PUBLIC_NODE.split("::")[0]
    first.parent.mkdir()
    first.write_text("from tests.official.harness import PublicServiceBlocked\n"
                     "def test_official_editor_manual_apply_and_replay():\n    raise PublicServiceBlocked(429)\n")
    later_node = "tests/test_realtime_official_integration.py::test_realtime_official_session_create"
    later = tmp_path / later_node.split("::")[0]
    later.write_text("def test_realtime_official_session_create():\n"
                     "    assert True  # only runs if fail-fast is gone\n")
    assert gate.pytest_worker([PUBLIC_NODE, later_node]) == 0
    output = capsys.readouterr().out
    result = json.loads(next(line[len(gate.PREFIX):] for line in output.splitlines() if line.startswith(gate.PREFIX)))
    # No fail-fast: the case after the blocked one still runs, so a blocked public
    # call cannot hide the verdict of everything queued behind it.
    assert result["passed"] == [later_node] and result["not_run"] == []
    assert result["status"] == "WARN" and result["unverified"] == [PUBLIC_NODE]
    assert result["failures"] == [] and result["owned_cleanup"] == "UNCONFIRMED"


def test_progress_filter_forwards_verdicts_but_never_assertion_text():
    # Real pytest -v lines, including the trailing percentage column.
    forward = [
        "tests/test_editor_official_safety.py::test_x PASSED                  [ 12%]",
        ".tmpfmt/test_fmt.py::test_no FAILED                                  [100%]",
        "E:\\proj\\tests\\test_a.py::test_y[add-temp] FAILED",
    ]
    drop = [
        "FAILED tests/test_x.py::test_y - Failed: DID NOT RAISE CooldownStop",
        "FAILED tests/test_x.py::test_y - AssertionError: token=SECRET",
        'OBLP_REQUIRED_RESULT={"status":"PASS"}',
        "========================= 1 failed, 1 passed in 0.01s =========================",
    ]
    assert all(gate._PROGRESS_RE.search(line) for line in forward)
    assert not any(gate._PROGRESS_RE.search(line) for line in drop)


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_direct_public_response_is_released_and_never_replayed(monkeypatch, status):
    import aiohttp
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
    observed_calls, charges, rate_limits = [], [], []
    response = SimpleNamespace(status=status, headers={}, released=False)
    def release():
        response.released = True
    response.release = release
    async def request(self, method, url, *args, **kwargs):
        observed_calls.append((method, url))
        return response
    async def reserve(kind):
        charges.append(kind)
        return 20
    async def observe(header):
        rate_limits.append(header)
    async def run_until(pending, remaining):
        return await pending
    cooldown = SimpleNamespace(reserve=reserve, observe_429=observe)
    monkeypatch.setattr(aiohttp.ClientSession, "_request", request)
    monkeypatch.setattr(EditorBridgeClient, "create_session", EditorBridgeClient.create_session)
    monkeypatch.setattr(gate, "cooldown_helper", lambda: SimpleNamespace(
        PublicCooldown=SimpleNamespace(from_environment=lambda: cooldown), run_until=run_until))
    observed = gate.install_public_pacing()
    with pytest.raises(PublicServiceBlocked) as caught:
        asyncio.run(aiohttp.ClientSession._request(SimpleNamespace(), "POST", "https://usercontent.luckperms.net/post"))
    assert caught.value.http_status == status and caught.value.__cause__ is None
    assert response.released and len(observed_calls) == 1 and charges == ["python_public_posts"]
    assert rate_limits == ([None] if status == 429 else [])
    assert {key: observed[key] for key in ("snapshot_requests", "python_public_posts", "retry_attempts")} == {
        "snapshot_requests": 0, "python_public_posts": 1, "retry_attempts": 0}
    observations = observed["rate_limit_observations"]
    assert len(observations) == (1 if status == 429 else 0)
    if observations:
        assert observations[0]["source"] == "public_upload"
        assert observations[0]["header_present"] is False


@pytest.mark.parametrize("method,url,status", [
    ("POST", "http://127.0.0.1:18081/session", 503),
    ("GET", "https://usercontent.luckperms.net/post", 429),
    ("POST", "https://usercontent.luckperms.net/other", 503),
    ("POST", "https://usercontent.luckperms.net/post?other=1", 429),
    ("POST", "https://usercontent.luckperms.net/post", 401),
    ("POST", "https://usercontent.luckperms.net/post", 500),
    ("POST", "https://usercontent.luckperms.net/post", 201),
])
def test_other_requests_and_statuses_not_downgraded(monkeypatch, method, url, status):
    import aiohttp
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
    async def request(*args, **kwargs):
        return response
    async def reserve(kind):
        return 20
    async def observe(header):
        pass
    async def run_until(pending, remaining):
        return await pending
    response = SimpleNamespace(status=status, headers={}, release=lambda: pytest.fail("Unexpected response release"))
    monkeypatch.setattr(aiohttp.ClientSession, "_request", request)
    monkeypatch.setattr(EditorBridgeClient, "create_session", EditorBridgeClient.create_session)
    monkeypatch.setattr(gate, "cooldown_helper", lambda: SimpleNamespace(PublicCooldown=SimpleNamespace(
        from_environment=lambda: SimpleNamespace(reserve=reserve, observe_429=observe)), run_until=run_until))
    gate.install_public_pacing()
    assert asyncio.run(aiohttp.ClientSession._request(SimpleNamespace(), method, url)) is response


@pytest.mark.parametrize("failure", [TimeoutError(), ConnectionResetError(), RuntimeError("PUBLIC_RETRY_AFTER_INVALID")])
def test_unknown_write_and_cooldown_error_remain_hard(monkeypatch, failure):
    import aiohttp
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
    calls = []
    response = SimpleNamespace(status=429, headers={}, released=False)
    response.release = lambda: setattr(response, "released", True)
    async def request(*args, **kwargs):
        calls.append(1)
        if not isinstance(failure, RuntimeError):
            raise failure
        return response
    async def reserve(kind):
        return 20
    async def observe(header, **kwargs):
        raise failure
    async def run_until(pending, remaining):
        return await pending
    monkeypatch.setattr(aiohttp.ClientSession, "_request", request)
    monkeypatch.setattr(EditorBridgeClient, "create_session", EditorBridgeClient.create_session)
    monkeypatch.setattr(gate, "cooldown_helper", lambda: SimpleNamespace(PublicCooldown=SimpleNamespace(
        from_environment=lambda: SimpleNamespace(reserve=reserve, observe_429=observe)), run_until=run_until))
    gate.install_public_pacing()
    with pytest.raises(type(failure)) as caught:
        asyncio.run(aiohttp.ClientSession._request(SimpleNamespace(), "POST", "https://usercontent.luckperms.net/post",
            data=b"fixed proposal", allow_redirects=False))
    assert caught.value is failure and calls == [1]
    assert response.released is isinstance(failure, RuntimeError)


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_final_warning_selection_and_exit_policy(status):
    result = warning_result(status=status)
    assert gate.is_public_warning_result(result)
    assert len(result["expected_nodes"]) == 29 and len(result["unverified"]) == 1
    assert len(result["passed"]) == 10 and len(result["not_run"]) == 18
    assert gate.integration_exit_code(result) == 0 and gate.integration_exit_code(result, True) == 1
    assert gate.integration_exit_code({"status": "PASS"}) == 0
    assert gate.integration_exit_code({"status": "PASS"}, True) == 1
    assert gate.integration_exit_code({"status": "COLLECTION_VERIFIED"}, True) == 1
    assert gate.integration_exit_code({"status": "PASS", "expected_nodes": list(gate.COSTS), "passed": []}) == 1


@pytest.mark.parametrize("mutation", [
    lambda r: r.update(private_directory_cleanup="UNCONFIRMED"),
    lambda r: r.update(verified_complete=True),
    lambda r: r.update(error_type="TimeoutError"),
    lambda r: r.update(collection_only=True),
    lambda r: r["failures"].append({"nodeid": PUBLIC_NODE, "phase": "teardown", "reason": "CLEANUP_FAIL"}),
    lambda r: r["phases"][-1].update(owned_cleanup="UNCONFIRMED"),
    lambda r: r["phases"][-1].update(status="FAIL"),
    lambda r: r["public_warnings"][0].update(http_status=500),
    lambda r: r["public_warnings"][0].update(reason="SECRET_OR_RAW_HTTP429"),
    lambda r: r["public_warnings"][0].update(phase="teardown"),
    lambda r: r["public_warnings"][0].update(nodeid=gate.REST[0]),
    lambda r: r["public_warnings"].append(deepcopy(r["public_warnings"][0])),
    lambda r: r["passed"].extend(r["unverified"]),
    lambda r: r["unverified"].extend(r["not_run"]),
    lambda r: r["expected_nodes"].pop(),
])
def test_malformed_or_hard_failure_warning_claim_rejected(mutation):
    result = warning_result()
    mutation(result)
    assert not gate.is_public_warning_result(result)
    assert gate.integration_exit_code(result) == 1


def test_managed_typed_block_call_and_repeated_teardown_property():
    node = gate.MANAGED[2]
    checker = gate.ExactGate([node])
    value = managed_result()
    for when in ("call", "teardown"):
        report = SimpleNamespace(nodeid=node, when=when, failed=when == "call", passed=when == "teardown",
            skipped=False, user_properties=[("managed_result", json.dumps(value))])
        checker.pytest_runtest_logreport(report)
    assert not checker.failed and checker.unverified == {node} and checker.passed == set()
    assert checker.owned_cleanup() == "PASS"
    assert checker.public_warnings == [gate.public_warning_entry(node, value["public_warning"])]


@pytest.mark.parametrize("mutation", [
    lambda r: r.update(blocked_stage="create_session_snapshot_upload"),
    lambda r: r.update(stage="startup"),
    lambda r: r.update(error_type="BridgeHTTPError"),
    lambda r: r.update(retained_root_cleanup_pending=1),
    lambda r: r.update(finally_all_owned_resources_closed="UNCONFIRMED"),
    lambda r: r["cleanup_errors"].append("RuntimeError"),
    lambda r: r["cycles"][0]["stages"].update(startup="FAIL"),
])
def test_managed_other_failure_or_cleanup_never_warning(mutation):
    value = managed_result()
    mutation(value)
    checker = gate.ExactGate([gate.MANAGED[2]])
    report = call_report(node=gate.MANAGED[2])
    report.user_properties = [("managed_result", json.dumps(value))]
    checker.pytest_runtest_logreport(report)
    assert checker.failed and checker.public_warnings == []


def test_nested_managed_proof_required_in_final_warning_validator():
    result = warning_result("editor-core")
    core, managed = gate.plan("editor-core")[0]
    node = gate.MANAGED[2]
    result["phases"] = [phase_result(core[1]), phase_result(managed[1], node)]
    result["phases"][-1]["managed_results"] = {node: managed_result()}
    result["passed"] = core[1]
    result["public_warnings"] = result["phases"][-1]["public_warnings"]
    result["unverified"] = [node]
    result["not_run"] = []
    assert gate.is_public_warning_result(result)
    result["phases"][-1]["managed_results"][node]["cleanup_errors"].append("RuntimeError")
    assert not gate.is_public_warning_result(result)


def test_execute_break_closes_private_directory_before_final_warning(monkeypatch, tmp_path):
    h = gate.helper()
    monkeypatch.setattr(h, "cache_home", lambda: tmp_path)
    monkeypatch.setattr(h, "bootstrap", lambda directory: None)
    monkeypatch.setattr(gate, "helper", lambda: h)
    roots = []
    async def phase(directory, kind, nodes, collect):
        roots.append(directory.parent)
        return phase_result(nodes, next((n for n in nodes if gate.COSTS[n] > 0), None))
    monkeypatch.setattr(gate, "phase", phase)
    result = asyncio.run(gate.execute("full", 48))
    assert result["status"] == "WARN" and gate.is_public_warning_result(result)
    assert len(roots) == 3 and all(not root.exists() for root in roots)
    assert result["private_directory_cleanup"] == "PASS" and result["verified_complete"] is False


def test_early_hard_failure_also_records_actual_directory_cleanup(monkeypatch, tmp_path):
    h = gate.helper()
    monkeypatch.setattr(h, "cache_home", lambda: tmp_path)
    monkeypatch.setattr(h, "bootstrap", lambda directory: None)
    monkeypatch.setattr(gate, "helper", lambda: h)
    async def phase(directory, kind, nodes, collect):
        return {"status": "FAIL", "passed": [], "owned_cleanup": "PASS",
                "failures": [{"nodeid": nodes[0], "phase": "call", "reason": "ASSERTION_OR_PROTOCOL_FAILURE"}]}
    monkeypatch.setattr(gate, "phase", phase)
    result = asyncio.run(gate.execute("local", 0))
    assert result["status"] == "FAIL" and result["private_directory_cleanup"] == "PASS"
    assert result["unverified"] == [] and len(result["not_run"]) == 9


@pytest.mark.parametrize("require_complete,as_error", [(False, False), (True, False), (False, True)])
def test_main_writes_prefix_before_real_python_warning(monkeypatch, tmp_path, capsys, require_complete, as_error):
    result = warning_result()
    output = tmp_path / "new-fixture-report.json"
    async def execute(*args):
        return result
    monkeypatch.setattr(gate, "execute", execute)
    monkeypatch.setattr(gate, "authorize", lambda *args: None)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    args = [str(gate.SCRIPT), "--scope", "full", "--report", str(output)]
    if require_complete:
        args.append("--require-complete")
    monkeypatch.setattr("sys.argv", args)
    with warnings.catch_warnings():
        warnings.simplefilter("error" if as_error else "always", gate.PublicIntegrationWarning)
        if as_error:
            with pytest.raises(gate.PublicIntegrationWarning):
                gate.main()
        else:
            with pytest.warns(gate.PublicIntegrationWarning, match="Public integration WARN"):
                assert gate.main() == int(require_complete)
    text = capsys.readouterr().out
    assert text.startswith(gate.PREFIX) and "::warning::Public integration WARN" in text
    assert json.loads(output.read_text())["status"] == "WARN"
    assert "SECRET" not in text and "HTTP" not in text


def test_release_policy_requires_all_actual_phase_counts():
    planned = gate.plan("full")[0]
    result = {"status": "PASS", "scope": "FULL_EDITOR_E2E", "expected_nodes": list(gate.COSTS),
              "passed": list(gate.COSTS), "collection_only": False, "private_directory_cleanup": "PASS",
              "failures": [], "public_warnings": [], "phases": [phase_result(nodes) for _, nodes in planned]}
    assert gate.integration_exit_code(result, True) == 0
    result["phases"][2]["passed"].pop()
    assert gate.integration_exit_code(result, True) == 1
