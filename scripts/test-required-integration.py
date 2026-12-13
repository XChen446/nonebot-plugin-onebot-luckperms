"""Owned integration gate: hard errors fail; typed public availability is WARN.

WARN is incomplete verification, never a pytest PASS. Formal release uses
--require-complete to require all 29 actual passed calls and owned cleanup.
LOCAL_E2E is ten tests, not full-project verification.

FULL_EDITOR_E2E covers all 29 original tests; realtime coverage is session creation
and typed denials, NOT browser trust/signature/socket E2E. Public uploads are a
reviewed conservative reservation (including JVM snapshots), not JVM telemetry.
No external server attachment, production configuration, or automatic retry.
The reviewed plan is not attempt telemetry: shared owned-run state precharges
observed Python POSTs and possible JVM snapshot reservations. Hidden upstream
429 mapped to bridge 503 remains fail-stop, not proof for retry or cooldown.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack
import importlib.util
import json
import os
import re
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import warnings

PUBLIC_REASONS = {429: "PUBLIC_RATE_LIMIT_429", 502: "PUBLIC_SERVICE_UNAVAILABLE",
                  503: "PUBLIC_SERVICE_UNAVAILABLE", 504: "PUBLIC_SERVICE_UNAVAILABLE"}


class PublicIntegrationWarning(RuntimeWarning):
    """Incomplete public integration, never acceptance or a pytest pass."""

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).resolve()
PREFIX = "OBLP_REQUIRED_RESULT="
# Only a test node id and its verdict are forwarded live. Assertion bodies and
# HTTP details stay inside the worker so no secret reaches the job log.
_PROGRESS_RE = re.compile(
    r"\S*\.py::\S+\s+(?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b")
VERSION = "5.5.93"
MAX_PUBLIC_BUDGET = 48
REST = ["tests/test_official_integration.py::" + n for n in (
    "test_create_user_is_identity_mapping_not_permission_storage",
    "test_inheritance_two_groups_and_multivalued_context",
    "test_wildcard_exact_deny_and_undefined",
    "test_weight_conflicts_follow_official_sibling_order_not_blanket_deny",
    "test_temporary_expiry_and_exact_revocation_have_no_python_stale_cache",
    "test_envsuperusers_reserved_group_sync_revokes_removed_members",
    "test_real_transport_disconnect_is_error_not_cached_allow",
    "test_declared_default_node_is_granted_in_the_default_group")]
MANAGED = ["tests/test_managed_official_integration.py::" + n for n in (
    "test_unknown_version_fails_before_download_or_java",
    "test_real_managed_root_lifecycle_permissions_and_repeated_cycles",
    "test_real_managed_manual_editor_apply_readback_and_replay")]
CORE = {
    "tests/test_editor_official_integration.py::test_official_editor_manual_apply_and_replay": 2,
    **{"tests/test_editor_chat_integration.py::test_chat_editor_apply_actual_backend[" + s + "]": 2
       for s in ("global", "user", "group")},
    "tests/test_realtime_official_integration.py::test_realtime_official_session_create": 1,
    "tests/test_realtime_safety.py::test_real_single_session_typed_binding_and_withdrawal_zero_side_effects": 1,
}
SAFETY = {"tests/test_editor_official_safety.py::" + n: cost for n, cost in (
    ("test_official_safety_owner_and_proposal_code_binding", 3),
    ("test_official_safety_apply_permission_revoked_after_create", 2),
    ("test_official_safety_external_snapshot_conflict", 2),
    ("test_official_safety_reserved_inheritance_change[add]", 2),
    ("test_official_safety_reserved_inheritance_change[remove]", 2),
    ("test_official_safety_inheritance_target_needs_no_holder_membership", 2),
    *[("test_official_safety_changed_unsupported_inheritance_first_stage[" + op + "-" + v + "]", 2)
      for op in ("add", "remove") for v in ("temporary", "false")],
    ("test_official_safety_unknown_session", 0))}
SECURITY = {"tests/test_editor_official_security.py::test_enabled_group_membership_preflight": 5}
COSTS = {**dict.fromkeys(REST + MANAGED[:2], 0), MANAGED[2]: 2, **CORE, **SAFETY, **SECURITY}
FLAGS = ("OBLP_INTEGRATION_ALLOW_WRITES", "OBLP_INTEGRATION_ALLOW_BUILTIN_RESET",
         "OBLP_EDITOR_INTEGRATION_ALLOW_WRITES", "OBLP_EDITOR_CHAT_ALLOW_WRITES",
         "OBLP_EDITOR_SAFETY_ALLOW_WRITES", "OBLP_EDITOR_SECURITY_ALLOW_WRITES",
         "OBLP_REALTIME_ALLOW_WRITES", "OBLP_REALTIME_SAFETY_ALLOW_WRITES",
         "OBLP_MANAGED_INTEGRATION_ALLOW_WRITES")


def helper():
    spec = importlib.util.spec_from_file_location("_required_managed_helper", ROOT / "scripts/test-managed.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plan(scope, budget=MAX_PUBLIC_BUDGET):
    if not 0 <= budget <= MAX_PUBLIC_BUDGET:
        raise ValueError("Public budget must be between 0 and 48")
    groups = {
        "local": [("managed", MANAGED[:2]), ("rest", REST)],
        "editor-core": [("core", list(CORE)), ("managed", MANAGED[2:])],
        "editor-safety": [("safety", list(SAFETY))],
        "editor-security": [("safety", list(SECURITY))],
        "full": [("managed", MANAGED[:2]), ("rest", REST), ("core", list(CORE)),
                 ("safety", list(SAFETY) + list(SECURITY)), ("managed", MANAGED[2:])],
    }
    phases = groups[scope]
    nodes = [node for _, selected in phases for node in selected]
    reservation = sum(COSTS[node] for node in nodes)
    if reservation > budget:
        raise ValueError("Public upload reservation exceeds authorized budget")
    assert len(nodes) == len(set(nodes))
    return phases, reservation


def authorize(scope, env=None):
    env = os.environ if env is None else env
    if env.get("OBLP_REQUIRED_LOCAL_ALLOW_WRITES") != "1":
        raise ValueError("Explicit owned local integration authorization required")
    if scope != "local" and env.get("OBLP_REQUIRED_PUBLIC_ALLOW_WRITES") != "1":
        raise ValueError("Explicit low-frequency public integration authorization required")


def fixed_ports():
    # Reserve both simultaneously; never kill or adopt an external listener.
    with socket.socket() as first, socket.socket() as second:
        # POSIX permits rebinding after an owned listener leaves TIME_WAIT.
        # A live listener still conflicts. Windows keeps exclusive bind semantics.
        if os.name == "posix":
            for reservation in (first, second):
                reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        for reservation, port, endpoint in ((first, 18080, "rest"), (second, 18081, "bridge")):
            try:
                reservation.bind(("127.0.0.1", port))
            except OSError as error:
                error.oblp_port_endpoint = endpoint
                raise
    return 18080, 18081


def cooldown_helper():
    spec = importlib.util.spec_from_file_location("_required_public_cooldown", ROOT / "scripts/public-cooldown.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def child_environment(directory, public_scope=None, *, bridge_env=None):
    env = helper().child_environment(directory, bridge_env=bridge_env)
    env.update({flag: "1" for flag in FLAGS})
    env.update(OBLP_REQUIRE_REAL_TESTS="1", JAVA_TOOL_OPTIONS="-Xmx256m -XX:ActiveProcessorCount=2")
    # Only a validated parent-owned scope is inherited; warm cache/lib env remains
    # in the managed allowlist. No token from arbitrary application env is adopted
    # by execute(), which creates the scope before clearing parent environment.
    keys = cooldown_helper().SCOPE_KEYS
    if public_scope is not None:
        for key in keys:
            env.pop(key, None)
        env.update(public_scope.environment())
    if any(key in env for key in keys):
        cooldown_helper().PublicCooldown.from_environment(env)
    return env


def install_public_pacing():
    """Retry only exact bytebin uploads explicitly rejected with 429.

    Immutable upload bytes are reused; apply/trust and unknown outcomes never replay.
    Every retry is charged before dispatch and follows shared exponential cooldown.
    """
    import aiohttp
    from urllib.parse import urlsplit
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
    pacing = cooldown_helper()
    cooldown = pacing.PublicCooldown.from_environment()
    observed = {"snapshot_requests": 0, "python_public_posts": 0, "retry_attempts": 0,
                "rate_limit_observations": []}
    pacing_started = time.monotonic()
    request = aiohttp.ClientSession._request
    async def paced_request(self, method, url, *args, **kwargs):
        parts = urlsplit(str(url))
        public = parts.scheme == "https" and parts.hostname == "usercontent.luckperms.net"
        direct_post = (public and method.upper() == "POST" and parts.path == "/post"
                       and parts.port in (None, 443) and parts.username is None
                       and parts.password is None and not parts.query and not parts.fragment)
        replayable = direct_post and isinstance(kwargs.get("data"), bytes) and not kwargs.get("allow_redirects", True)
        for attempt in range(1, 5):
            remaining = None
            if public and method.upper() == "POST":
                remaining = (await cooldown.reserve("python_public_posts") if attempt == 1 else
                             await cooldown.reserve("python_public_posts", attempt=attempt, rejected_upload=True))
                observed["python_public_posts"] += 1
                observed["retry_attempts"] += int(attempt > 1)
            self._retry_connection = False
            pending = request(self, method, url, *args, **kwargs)
            response = await pending if remaining is None else await pacing.run_until(pending, remaining)
            if response.status == 429:
                if direct_post:
                    response.release()
                header = response.headers.get("Retry-After")
                # Local no-header policy spans the upstream source's 10-minute default window.
                # Deployment limits may differ; server Retry-After remains authoritative.
                minimum = min(360, 90 * 2 ** (attempt - 1)) if replayable else 0
                try:
                    delay = (await cooldown.observe_429(header, minimum=minimum, final=attempt == 4) if replayable else
                             await cooldown.observe_429(header))
                except BaseException:
                    response.release()
                    raise
                observations = observed["rate_limit_observations"]
                if len(observations) < 32:
                    observations.append({"source": "public_upload" if direct_post else "other",
                        "header_present": header is not None, "retry_after_seconds": delay,
                        "elapsed_seconds": round(time.monotonic() - pacing_started, 3)})
                if replayable and attempt < 4:
                    continue
            if direct_post and response.status in PUBLIC_REASONS:
                response.release()
                from tests.official.harness import PublicServiceBlocked
                raise PublicServiceBlocked(response.status) from None
            return response
    create = EditorBridgeClient.create_session
    async def paced_create(self, *args, **kwargs):
        remaining = await cooldown.reserve("snapshot_reservations")
        observed["snapshot_requests"] += 1
        return await pacing.run_until(create(self, *args, **kwargs), remaining)
    aiohttp.ClientSession._request = paced_request
    EditorBridgeClient.create_session = paced_create
    return observed


def public_warning_entry(nodeid, value):
    """Project only reviewed, typed public evidence; never parse exception text."""
    if (not isinstance(nodeid, str) or nodeid not in COSTS or COSTS[nodeid] <= 0 or not isinstance(value, dict)
            or set(value) != {"reason", "http_status"}
            or type(value.get("http_status")) is not int
            or value["http_status"] not in PUBLIC_REASONS
            or value.get("reason") != PUBLIC_REASONS[value["http_status"]]):
        return None
    return {"nodeid": nodeid, "phase": "call", **value}


def managed_public_warning(nodeid, result):
    if (not isinstance(result, dict) or nodeid != MANAGED[2] or result.get("mode") != "editor"
            or result.get("status") != "actualBlocked"
            or result.get("error_type") != "PublicServiceBlocked"
            or result.get("blocked_stage") != "proposal_upload"
            or result.get("stage") != "behavior"
            or result.get("finally_all_owned_resources_closed") != "PASS"
            or result.get("cleanup_errors") != [] or result.get("reasons")
            or type(result.get("retained_root_cleanup_pending")) is not int
            or result["retained_root_cleanup_pending"] != 0
            or not isinstance(result.get("cycles"), list) or len(result["cycles"]) != 1):
        return None
    for cycle in result.get("cycles", []):
        if (not isinstance(cycle, dict) or cycle.get("status") != "actualBlocked"
                or cycle.get("cleanup") != "PASS" or cycle.get("stages", {}).get("cleanup") != "PASS"
                or any(state == "FAIL" and stage != "behavior"
                       for stage, state in cycle.get("stages", {}).items())
                or cycle.get("diagnostic", {}).get("cleanup_errors")
                or cycle.get("diagnostic", {}).get("failure_class") not in (None, "PublicServiceBlocked")):
            return None
    entry = public_warning_entry(nodeid, result.get("public_warning"))
    return entry if entry is not None and result.get("http_status") == entry["http_status"] else None


def _node_list(value):
    return (isinstance(value, list) and all(isinstance(n, str) for n in value)
            and len(value) == len(set(value)))


def _warning_claims(result, expected):
    claims = result.get("public_warnings")
    if not isinstance(claims, list) or not claims or result.get("failures") != []:
        return False
    nodes = []
    for claim in claims:
        if (not isinstance(claim, dict) or set(claim) != {"nodeid", "phase", "reason", "http_status"}
                or claim.get("phase") != "call" or not isinstance(claim.get("nodeid"), str)
                or claim.get("nodeid") not in expected):
            return False
        selected = public_warning_entry(claim["nodeid"], {k: claim[k] for k in ("reason", "http_status")})
        if selected != claim:
            return False
        nodes.append(claim["nodeid"])
    passed, unverified, not_run = (result.get(k) for k in ("passed", "unverified", "not_run"))
    return (all(_node_list(v) for v in (passed, unverified, not_run))
            and len(nodes) == len(set(nodes)) and set(unverified) == set(nodes)
            and set(passed).isdisjoint(unverified) and set(not_run).isdisjoint(passed + unverified)
            and set(passed + unverified + not_run) == set(expected))


def is_public_warning_result(result):
    """Data-only final WARN contract, usable without importing integration tests."""
    if (not isinstance(result, dict) or result.get("status") != "WARN"
            or result.get("collection_only") is not False
            or result.get("private_directory_cleanup") != "PASS"
            or result.get("cleanup_errors") or result.get("cleanup_error_type")
            or result.get("error_type") or result.get("reasons")
            or result.get("verified_complete") is not False
            or not isinstance(result.get("scope"), str)):
        return False
    expected = result.get("expected_nodes")
    scope = {"LOCAL_E2E": "local", "FULL_EDITOR_E2E": "full", "EDITOR-CORE": "editor-core",
             "EDITOR-SAFETY": "editor-safety", "EDITOR-SECURITY": "editor-security"}.get(result.get("scope"))
    if scope is None or not _node_list(expected):
        return False
    selection = [n for _, nodes in plan(scope)[0] for n in nodes]
    if set(expected) != set(selection) or not _warning_claims(result, expected):
        return False
    phases = result.get("phases")
    if not isinstance(phases, list) or not phases:
        return False
    claims, passed = [], []
    planned = plan(scope)[0]
    if len(phases) > len(planned):
        return False
    for index, phase_result in enumerate(phases):
        nodes = planned[index][1]
        if (not isinstance(phase_result, dict) or phase_result.get("owned_cleanup") != "PASS"
                or phase_result.get("cleanup_errors") or phase_result.get("error_type") or phase_result.get("reasons")
                or phase_result.get("failures") != [] or phase_result.get("collection_only") is not False
                or not _node_list(phase_result.get("collected"))
                or set(phase_result["collected"]) != set(nodes)):
            return False
        if phase_result.get("status") == "WARN":
            if index != len(phases) - 1 or not _warning_claims(phase_result, nodes):
                return False
            for claim in phase_result["public_warnings"]:
                if claim["nodeid"] == MANAGED[2]:
                    managed = phase_result.get("managed_results", {})
                    if not isinstance(managed, dict):
                        return False
                    validated = helper().sanitize_managed_result(managed.get(MANAGED[2]))
                    if managed_public_warning(MANAGED[2], validated) != claim:
                        return False
            claims.extend(phase_result["public_warnings"])
        elif phase_result.get("status") == "PASS":
            if (not _node_list(phase_result.get("passed")) or set(phase_result["passed"]) != set(nodes)
                    or phase_result.get("public_warnings", []) or phase_result.get("unverified", [])):
                return False
        else:
            return False
        passed.extend(phase_result["passed"])
    return claims == result["public_warnings"] and passed == result["passed"]


def integration_exit_code(result, require_complete=False):
    if not isinstance(result, dict):
        return 1
    if result.get("status") == "WARN":
        return 0 if not require_complete and is_public_warning_result(result) else 1
    if result.get("status") == "COLLECTION_VERIFIED":
        return 1 if require_complete else 0
    if result.get("status") != "PASS":
        return 1
    # Compatibility for local fake-PASS unit fixtures; actual reports declare
    # exact selectors and may not claim PASS with missing call counts.
    expected = result.get("expected_nodes")
    if expected is not None and (not _node_list(expected) or not _node_list(result.get("passed"))
                                or set(expected) != set(result["passed"])):
        return 1
    if result.get("failures") or result.get("public_warnings") or result.get("error_type") or result.get("cleanup_errors"):
        return 1
    if require_complete:
        phases = result.get("phases")
        if (result.get("scope") != "FULL_EDITOR_E2E" or expected is None
                or set(expected) != set(COSTS) or result.get("collection_only") is not False
                or result.get("private_directory_cleanup") != "PASS"
                or result.get("failures") != [] or not isinstance(phases, list) or len(phases) != 5):
            return 1
        for phase_result, (_, nodes) in zip(phases, plan("full")[0]):
            if (not isinstance(phase_result, dict) or phase_result.get("status") != "PASS"
                    or phase_result.get("owned_cleanup") != "PASS"
                    or phase_result.get("failures") != [] or phase_result.get("cleanup_errors")
                    or phase_result.get("error_type") or phase_result.get("public_warnings")
                    or phase_result.get("collection_only") is not False
                    or not _node_list(phase_result.get("passed")) or set(phase_result["passed"]) != set(nodes)
                    or not _node_list(phase_result.get("collected")) or set(phase_result["collected"]) != set(nodes)):
                return 1
    return 0


class ExactGate:
    def __init__(self, nodes):
        self.nodes = set(nodes)
        self.collected = set()
        self.passed = set()
        self.failed = False
        self.infrastructure_failure = False
        self.failure_evidence = []
        self.managed_results = {}
        self.managed_helper = helper()
        self.typedblock_call = {}
        self.public_warnings = []
        self.unverified = set()
        self.hard_failed = set()
        # Keep plan/CLI imports independent of pytest; only workers create gates.
        import pytest
        pytest.hookimpl(hookwrapper=True)(type(self).pytest_runtest_makereport)

    def pytest_runtest_makereport(self, item, call):
        outcome = yield
        report = outcome.get_result()
        if (item.nodeid not in self.nodes or call.when != "call" or call.excinfo is None
                or not report.failed or hasattr(report, "wasxfail")):
            return
        from tests.official.harness import PublicServiceBlocked
        error = call.excinfo.value
        if type(error) is PublicServiceBlocked:
            entry = public_warning_entry(item.nodeid, error.evidence)
            if entry is not None:
                self.typedblock_call[item.nodeid] = entry
                report.user_properties.append(("public_service_warning", error.evidence))
        # The actual pytest outcome stays FAILED; the parent gates final WARN.

    def owned_cleanup(self, collect=False):
        if collect:
            return "NOT_RUN"
        required = self.nodes.intersection(MANAGED[1:])
        return "PASS" if required and all(self.managed_results.get(node, {}).get(
            "finally_all_owned_resources_closed") == "PASS" for node in required) else "UNCONFIRMED"

    def pytest_collection_finish(self, session):
        self.collected = {item.nodeid for item in session.items}
        if self.collected != self.nodes or len(session.items) != len(self.nodes):
            import pytest
            pytest.exit("Required exact selector collection mismatch", returncode=1)
        # Original managed test bodies/assertions remain unchanged. Only their
        # fresh subprocess entry uses this wrapper to install test-only pacing.
        modules = {item.module for item in session.items if item.nodeid in MANAGED}
        for module in modules:
            original = module.run_worker
            def run_worker(*args, _original=original, _module=module, **kwargs):
                old = _module.SCRIPT
                try:
                    _module.SCRIPT = SCRIPT
                    return _original(*args, **kwargs)
                finally:
                    _module.SCRIPT = old
            module.run_worker = run_worker

    def pytest_runtest_logreport(self, report):
        managed = None
        if report.nodeid in self.nodes.intersection(MANAGED):
            properties = [value for key, value in getattr(report, "user_properties", ()) if key == "managed_result"]
            if properties:
                managed = (self.managed_helper.parse_managed_result(properties[0]) if len(properties) == 1
                           else self.managed_helper.sanitize_managed_result(None))
                expected_mode = ("unknown", "lifecycle", "editor")[MANAGED.index(report.nodeid)]
                if managed.get("mode") != expected_mode:
                    managed = self.managed_helper.sanitize_managed_result(None)
                previous = self.managed_results.get(report.nodeid)
                if previous is not None and previous != managed:
                    managed = self.managed_helper.sanitize_managed_result(None)
                self.managed_results[report.nodeid] = managed
        claim = None
        if (report.nodeid in self.nodes and report.when == "call" and report.failed
                and not report.skipped and not hasattr(report, "wasxfail")):
            claim = managed_public_warning(report.nodeid, self.managed_results.get(report.nodeid, {}))
            if claim is None and report.nodeid not in MANAGED:
                properties = [value for key, value in getattr(report, "user_properties", ())
                              if key == "public_service_warning"]
                if len(properties) == 1:
                    selected = public_warning_entry(report.nodeid, properties[0])
                    if selected is not None and self.typedblock_call.get(report.nodeid) == selected:
                        claim = selected
        if claim is not None:
            if report.nodeid not in self.unverified:
                self.public_warnings.append(claim)
                self.unverified.add(report.nodeid)
            return
        if (report.failed or report.skipped or hasattr(report, "wasxfail")
                or managed is not None and managed["status"] != "PASS"
                and managed_public_warning(report.nodeid, managed) is None):
            self.failed = True
            self.hard_failed.add(report.nodeid)
            if not report.failed and not report.skipped and not hasattr(report, "wasxfail"):
                self.failure_evidence.append({"nodeid": report.nodeid, "phase": report.when,
                                              "reason": "MANAGED_EVIDENCE_MISSING_OR_INVALID"})
        if report.skipped or hasattr(report, "wasxfail"):
            self.failure_evidence.append({"nodeid": report.nodeid, "phase": report.when,
                                          "reason": "SKIP_OR_XFAIL_NOT_ACCEPTANCE"})
        if report.failed and report.nodeid in MANAGED:
            managed = self.managed_results.get(report.nodeid, {})
            stage = managed.get("stage")
            reason = "MANAGED_" + stage.upper() + "_FAILURE" if stage in self.managed_helper.STAGES else "MANAGED_EVIDENCE_MISSING_OR_INVALID"
            if managed.get("reasons") == ["DIAGNOSTIC_INVALID"]:
                reason = "DIAGNOSTIC_INVALID"
            selected = {"nodeid": report.nodeid, "phase": report.when, "reason": reason}
            if "error_type" in managed:
                selected["error_type"] = managed["error_type"]
            self.failure_evidence.append(selected)
            if stage in {"provision", "startup", "restart", "shutdown", "cleanup"} or managed.get("status") == "actualBlocked":
                self.infrastructure_failure = True
        elif report.failed:
            # Existing non-managed marker classification only; never publish longrepr.
            text = str(getattr(report, "longrepr", ""))
            reason = "ASSERTION_OR_PROTOCOL_FAILURE"
            for marker, label in (("Builtin reset requires explicit isolated DB", "MISSING_ISOLATED_EXCLUSIVE_FLAGS"),
                    ("Builtin reset requires managed random probe", "MISSING_OWNED_PROBE_MARKER"),
                    ("HTTP 429", "PUBLIC_RATE_LIMIT_429"), ("PUBLIC_", "PUBLIC_COOLDOWN_OR_BUDGET_STOP"), ("HTTP 503", "SERVICE_UNAVAILABLE_503"),
                    ("HTTP 401", "AUTHENTICATION_401"), ("MissingOfficialEnvironment", "MISSING_REQUIRED_ENVIRONMENT"),
                    ("actualBlocked", "MANAGED_INFRA_FAILURE"), ("TimeoutError", "TRANSPORT_TIMEOUT")):
                if marker in text:
                    reason = label
                    break
            self.failure_evidence.append({"nodeid": report.nodeid, "phase": report.when, "reason": reason})
            if any(marker in text for marker in ("PUBLIC_", "HTTP 429", "HTTP 503", "HTTP 401",
                    "actualBlocked", "MissingOfficialEnvironment", "ClientConnectorError", "TimeoutError")):
                self.infrastructure_failure = True
        if report.when == "call" and report.passed and not hasattr(report, "wasxfail"):
            self.passed.add(report.nodeid)

    def pytest_sessionfinish(self, session, exitstatus):
        evidence_missing = any(self.managed_results.get(node, {}).get("status") != "PASS"
            for node in self.nodes.intersection(MANAGED))
        if (self.failed or self.passed != self.nodes or self.collected != self.nodes or evidence_missing) and exitstatus == 0:
            session.exitstatus = 1


def pytest_worker(nodes, collect=False):
    import pytest
    h = helper()
    h.bootstrap(Path.cwd().resolve())
    observed = install_public_pacing()
    gate = ExactGate(nodes)
    arguments = ["--noconftest", "-p", "pytest_asyncio.plugin", "-p", "no:cacheprovider",
                 "--rootdir", str(ROOT), "-o", "asyncio_mode=auto", "-v", "--tb=no"]
    if collect:
        arguments += ["--collect-only"]
        # Collection still must exactly match; call evidence is not expected here.
        gate.pytest_sessionfinish = lambda session, exitstatus: None
    arguments += [str(ROOT / n.split("::")[0]) + "::" + n.split("::", 1)[1] for n in nodes]
    code = pytest.main(arguments, plugins=[gate])
    warning_only = (not collect and code == pytest.ExitCode.TESTS_FAILED and not gate.failed
                    and not gate.failure_evidence and bool(gate.public_warnings)
                    and gate.collected == gate.nodes and gate.passed.isdisjoint(gate.unverified)
                    and all(gate.managed_results.get(node, {}).get("status") == "PASS"
                            or managed_public_warning(node, gate.managed_results.get(node, {})) is not None
                            for node in gate.nodes.intersection(MANAGED)))
    result = {"status": "WARN" if warning_only else "PASS" if code == 0 else "INFRA_FAILURE" if gate.infrastructure_failure else "FAIL",
               "expected_nodes": list(nodes), "collected": sorted(gate.collected),
               "passed": sorted(gate.passed), "failures": gate.failure_evidence,
               "public_warnings": gate.public_warnings, "unverified": sorted(gate.unverified),
               "not_run": sorted(gate.nodes - gate.passed - gate.unverified - gate.hard_failed),
               "observed_python_only": observed, "collection_only": collect,
               "managed_results": gate.managed_results,
               "owned_cleanup": gate.owned_cleanup(collect)}
    print(PREFIX + json.dumps(result))
    # Every selected case runs: one failure must not hide the rest from the report.
    return 0 if warning_only else int(code)


async def phase(directory, kind, nodes, collect=False):
    h = helper()
    env = child_environment(directory)
    service = None
    marker_client = None
    marker_ledger = None
    result = None
    primary = None
    evidence = {}
    current_stage = "provision"
    original_ports = None
    bridge_context = ExitStack()
    try:
        if kind != "managed" and not collect:
            from nonebot_plugin_onebot_luckperms.config import OBLPConfig
            from nonebot_plugin_onebot_luckperms.standalone import runtime
            from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient
            bridge_context.enter_context(h.bridge_helper().activate(VERSION))
            original_ports = runtime._ports
            runtime._ports = fixed_ports  # test owner only; restored after all cleanup
            # Exact official ConfigKeys environment names. Other calculation
            # settings remain official defaults in a fresh H2 database.
            strict = kind == "safety"
            os.environ["LUCKPERMS_ARGUMENT_BASED_COMMAND_PERMISSIONS"] = str(strict).lower()
            os.environ["LUCKPERMS_REQUIRE_SENDER_GROUP_MEMBERSHIP_TO_MODIFY"] = str(strict).lower()
            h.warm_dependencies(directory / "owned", {})
            cache = directory / "artifacts"
            if os.environ.get("OBLP_MANAGED_TEST_CACHE"):
                import shutil
                from nonebot_plugin_onebot_luckperms.standalone.cache import verify_cached_artifact
                from nonebot_plugin_onebot_luckperms.standalone.versions import resolve_version
                source = Path(os.environ["OBLP_MANAGED_TEST_CACHE"]).resolve()
                runtime._reject_links(source)
                cache.mkdir()
                spec = resolve_version(VERSION)
                for pin in (spec.standalone, spec.rest):
                    jar = source / (pin.sha256 + ".jar")
                    assert await verify_cached_artifact(jar, pin), "Warm cache pin invalid; no fallback"
                    shutil.copyfile(jar, cache / jar.name)
            observed_class = h.diagnostics_helper().observed_standalone_class(runtime, evidence)
            service = observed_class(OBLPConfig(oblp_standalone_version=VERSION,
                oblp_java_command=os.environ.get("OBLP_MANAGED_TEST_JAVA", "java"),
                oblp_standalone_startup_timeout=180, oblp_standalone_shutdown_timeout=3),
                data_dir=directory / "owned", cache_dir=directory / "artifacts")
            current_stage = "startup"
            await service.start()  # Download provisioning has no outer deadline.
            current_stage = "behavior"
            assert service.rest_url == "http://127.0.0.1:18080"
            assert service.bridge_url == "http://127.0.0.1:18081"
            from uuid import uuid4
            from nonebot_plugin_onebot_luckperms.backend import PermissionNode
            from tests.official.harness import EntityLedger
            marker_client = LuckPermsClient(service.rest_url, service.rest_api_key)
            assert not await marker_client.get_nodes("group", "default"), "Owned default group must grant nothing"
            marker_ledger = EntityLedger()
            marker = marker_ledger.group()
            key = "test.official.probe." + uuid4().hex
            await marker_client.create_group(marker)
            await marker_client.add_nodes("group", marker, [PermissionNode(key)])
            env.update(OBLP_OFFICIAL_ISOLATED_DB="1", OBLP_OFFICIAL_EXCLUSIVE_RUNTIME="1",
                       OBLP_OFFICIAL_PROBE_GROUP=marker, OBLP_OFFICIAL_PROBE_NODE=key)
            env.update(OBLP_INTEGRATION_URL=service.rest_url, OBLP_INTEGRATION_API_KEY=service.rest_api_key,
                       OBLP_EDITOR_INTEGRATION_URL=service.bridge_url, OBLP_EDITOR_INTEGRATION_KEY=service.bridge_key)
        command = [sys.executable, str(SCRIPT), "--pytest-worker", json.dumps(nodes)]
        if collect:
            command += ["--collect-only"]
        process = await asyncio.create_subprocess_exec(*command, cwd=directory, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        # Never cancel/kill the worker while it may own a JVM. Cancellation stops
        # new public admission, retains the observer and waits for original
        # owned worker cleanup before closing service/removing private roots.
        async def collect_output():
            """Drain both pipes, forwarding only node verdicts as they arrive."""
            # A transport without line-readable pipes is still observable.
            stdout_pipe = getattr(process, "stdout", None)
            stderr_pipe = getattr(process, "stderr", None)
            if stdout_pipe is None or getattr(stdout_pipe, "readline", None) is None:
                return await process.communicate()
            out, err = [], []

            async def pump(stream, keep, forward):
                while True:
                    line = await stream.readline()
                    if not line:
                        return
                    keep.append(line)
                    if forward:
                        text = line.decode("utf-8", "replace").rstrip()
                        if _PROGRESS_RE.search(text):
                            print("OBLP " + text, flush=True)

            await asyncio.gather(pump(stdout_pipe, out, True),
                                 pump(stderr_pipe, err, False))
            await process.wait()
            return b"".join(out), b"".join(err)

        observer = asyncio.create_task(collect_output())
        try:
            stdout, stderr = await asyncio.shield(observer)
        except asyncio.CancelledError:
            try:
                await cooldown_helper().PublicCooldown.from_environment(env).abort()
            except BaseException:
                # Even a damaged state/second cancellation cannot abandon a
                # child which may still own a JVM or an uncertain write.
                pass
            while not observer.done():
                try:
                    await asyncio.shield(observer)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break  # observer terminal error is retrieved below
            try:
                observer.result()
            except BaseException:
                pass
            raise
        # Never forward raw pytest/subprocess output: it may include HTTP secrets.
        lines = [line[len(PREFIX):] for line in stdout.decode("utf-8", "replace").splitlines() if line.startswith(PREFIX)]
        if len(lines) != 1:
            result = {"status": "INFRA_FAILURE", "error_type": "MissingStructuredWorkerEvidence", "passed": []}
            return result
        result = json.loads(lines[0])
        if not isinstance(result, dict):
            raise ValueError("Invalid structured worker evidence")
        if result.get("status") == "WARN" and (collect
                or not _node_list(result.get("collected")) or set(result["collected"]) != set(nodes)
                or not _warning_claims(result, nodes)):
            result["status"] = "INFRA_FAILURE"
        if process.returncode != 0 and result["status"] in {"PASS", "WARN"}:
            result["status"] = "INFRA_FAILURE"
        return result
    except BaseException as error:
        primary = error
        if isinstance(error, asyncio.CancelledError):
            raise
        result = {"status": "INFRA_FAILURE", "error_type": h.safe_error_type(error), "passed": [],
                  "stage": h.safe_stage(evidence.get("failure_stage", current_stage)), "owned_cleanup": "UNCONFIRMED"}
        # Fixed tokens and numeric errno only; never export paths or exception text.
        if isinstance(error, OSError) and type(error.errno) is int:
            result["errno"] = error.errno
        endpoint = getattr(error, "oblp_port_endpoint", None)
        if type(endpoint) is str and endpoint in {"rest", "bridge"}:
            result["operation"] = "port_reservation"
            result["endpoint"] = endpoint
        if service is not None:
            from nonebot_plugin_onebot_luckperms.faults import Fault, PHASES
            operation = getattr(service, "_phase", None)
            if type(operation) is str and operation in PHASES:
                result.setdefault("operation", operation)
            steps = getattr(service, "completed_steps", ())
            if isinstance(steps, (tuple, list)):
                result["completed_steps"] = [step for step in steps[:32] if type(step) is str and step in PHASES]
            fault = getattr(service, "fault", None)
            if isinstance(fault, Fault):
                evidence["fault"] = {"category": fault.category, "phase": fault.phase,
                    "source": fault.source, "status": fault.status,
                    "attempts": fault.attempts, "requests": fault.requests}
        return result
    finally:
        cleanup_errors = []
        try:
            if marker_ledger is not None:
                await marker_ledger.cleanup(marker_client, closers=[("marker REST", marker_client.close)])
            elif marker_client is not None:
                await marker_client.close()
        except BaseException as error:
            cleanup_errors.append(h.safe_error_type(error))
        try:
            if service is not None:
                urls = (service._rest_url, service._bridge_url)
                await service.close()
                await h.assert_closed(service, tuple(url for url in urls if url))
                if result is not None and not cleanup_errors:
                    result["owned_cleanup"] = "PASS" if service._process is not None else "NOT_STARTED"
        except BaseException as error:
            cleanup_errors.append(h.safe_error_type(error))
        try:
            cleanup_errors.extend(h.safe_error_type(error) for error in evidence.get("cleanup_errors", [])[:32])
            if result is not None and service is not None:
                try:
                    result["startup_diagnostic"] = h.safe_diagnostic(h.diagnostics_helper().snapshot(evidence))
                except BaseException as error:
                    cleanup_errors.append(h.safe_error_type(error))
                    result["reasons"] = ["DIAGNOSTIC_INVALID"]
            if cleanup_errors and result is not None:
                result.update(status="INFRA_FAILURE", owned_cleanup="UNCONFIRMED", cleanup_errors=cleanup_errors)
                if primary is None:
                    result["stage"] = "cleanup"
                    result["error_type"] = "RuntimeError"
            elif cleanup_errors and primary is None:
                raise RuntimeError("Owned cleanup unconfirmed")
        finally:
            try:
                if original_ports is not None:
                    runtime._ports = original_ports
            finally:
                bridge_context.close()


async def execute(scope, budget, collect=False, bridge_env=None):
    phases, reservation = plan(scope, budget)
    expected = [node for _, nodes in phases for node in nodes]
    report = {"status": "NOT_RUN", "scope": "LOCAL_E2E" if scope == "local" else
              "FULL_EDITOR_E2E" if scope == "full" else scope.upper(),
              "version": VERSION, "profile": "lp-5.5.93", "public_upload_upper_bound": reservation,
              "public_budget": budget, "collection_only": collect, "phases": [], "passed": [],
              "expected_nodes": expected, "public_warnings": [], "unverified": [],
              "not_run": list(expected), "failures": [], "verified_complete": False}
    home = helper().cache_home()
    home.mkdir(parents=True, exist_ok=True)
    # Deliberately outside TemporaryDirectory: cleanup/cancellation does not
    # reset used budget or cooldown. Parent creates fresh scope, never adopts ENV.
    public_scope = await cooldown_helper().PublicCooldown.create(home, budget)
    previous_cwd = Path.cwd()
    previous_env = dict(os.environ)
    class PrivateDirectory(tempfile.TemporaryDirectory):
        def __exit__(self, *args):
            os.chdir(previous_cwd)
            os.environ.clear()
            os.environ.update(previous_env)
            try:
                outcome = super().__exit__(*args)
                report["private_directory_cleanup"] = "PASS"
                return outcome
            except BaseException as error:
                report.update(status="INFRA_FAILURE", private_directory_cleanup="UNCONFIRMED",
                              cleanup_error_type=type(error).__name__)
                return False
    with PrivateDirectory(prefix="required-integration-", dir=home) as name:
        directory = Path(name).resolve()
        env = child_environment(directory, public_scope, bridge_env=bridge_env or {})
        # Parent bootstrap is isolated too; never adopt application env/driver.
        os.environ.clear()
        os.environ.update(env)
        os.chdir(directory)  # NoneBot dotenv discovery cannot reach repository/app configuration
        helper().bootstrap(directory)
        for index, (kind, nodes) in enumerate(phases):
            owned = directory / str(index)
            owned.mkdir()
            try:
                result = await phase(owned, kind, nodes, collect)
            except asyncio.CancelledError:
                try:
                    await public_scope.abort()
                except BaseException:
                    pass  # abort failure must never replace the original cancel
                raise
            except BaseException as error:
                result = {"status": "INFRA_FAILURE", "error_type": type(error).__name__,
                          "passed": [], "owned_cleanup": "UNCONFIRMED"}
            report["phases"].append(result)
            report["passed"] += result.get("passed", [])
            report["public_warnings"] += result.get("public_warnings", [])
            report["unverified"] += result.get("unverified", [])
            report["failures"] += result.get("failures", [])
            report["public_attempt_budget"] = await public_scope.summary()
            if result["status"] != "PASS":
                report["status"] = result["status"]
                break  # do not return before the actual private-directory cleanup
        os.chdir(previous_cwd)
    hard_failed = {item["nodeid"] for item in report["failures"] if "nodeid" in item}
    report["not_run"] = [node for node in expected if node not in
                         set(report["passed"] + report["unverified"]) | hard_failed]
    if report["status"] == "NOT_RUN":
        report["status"] = "COLLECTION_VERIFIED" if collect else "PASS"
    if report["status"] == "PASS" and (not collect and set(report["passed"]) != set(expected)
            or report["failures"] or report["public_warnings"]
            or not collect and any(p.get("owned_cleanup") != "PASS" for p in report["phases"])):
        report["status"] = "INFRA_FAILURE"
    if report["status"] == "WARN" and not is_public_warning_result(report):
        report["status"] = "INFRA_FAILURE"
    report["verified_complete"] = (report["status"] == "PASS" and not collect
                                    and set(report["passed"]) == set(COSTS))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("local", "editor-core", "editor-safety", "editor-security", "full"), default="local")
    parser.add_argument("--public-budget", type=int, default=MAX_PUBLIC_BUDGET)
    parser.add_argument("--report", type=Path, default=Path("required-integration-report.json"))
    parser.add_argument("--collect-only", action="store_true")
    parser.add_argument("--require-complete", action="store_true",
                        help="Release policy: require all 29 actual passed calls, not WARN or partial selection")
    parser.add_argument("--bridge-build", type=Path, help="Explicit checked source bridge-build.json; never package or production loader config")
    parser.add_argument("--pytest-worker", help=argparse.SUPPRESS)
    parser.add_argument("--worker", choices=("unknown", "lifecycle", "editor"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    if (args.pytest_worker or args.worker) and args.bridge_build:
        raise ValueError("Workers only accept marked parent bridge transfer")
    if args.pytest_worker:
        return pytest_worker(json.loads(args.pytest_worker), args.collect_only)
    if args.worker:
        # Original managed worker initializes its own driver before imports.
        h = helper()
        original = h.bootstrap
        def bootstrap(directory):
            root = original(directory)
            install_public_pacing()
            return root
        h.bootstrap = bootstrap
        return h.worker(args.worker)
    output = args.report.resolve()
    try:
        plan(args.scope, args.public_budget)  # budget check before any runtime IO
        if not args.collect_only:
            authorize(args.scope)
        bridge_env = helper().bridge_helper().environment(args.bridge_build) if args.bridge_build and not args.collect_only else {}
        result = asyncio.run(execute(args.scope, args.public_budget, args.collect_only, bridge_env))
    except asyncio.CancelledError:
        raise
    except BaseException as error:
        result = {"status": "INFRA_FAILURE", "scope": args.scope, "error_type": type(error).__name__, "passed": []}
    output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(PREFIX + json.dumps(result), flush=True)
    if is_public_warning_result(result):
        reasons = sorted({entry["reason"] for entry in result["public_warnings"]})
        message = ("Public integration WARN: " + str(len(result["unverified"]))
                   + " unverified, " + str(len(result["not_run"])) + " not run; " + ", ".join(reasons))
        if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
            print("::warning::" + message, flush=True)
        # -Werror naturally fails the process, but the written evidence stays WARN.
        warnings.warn(message, PublicIntegrationWarning, stacklevel=2)
    return integration_exit_code(result, args.require_complete)


if __name__ == "__main__":
    raise SystemExit(main())
