"""Fail-closed owned integration gate. LOCAL_E2E is nine tests, not full-project verification.

FULL_EDITOR_E2E covers all 28 original tests; realtime coverage is session creation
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
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).resolve()
PREFIX = "OBLP_REQUIRED_RESULT="
VERSION = "5.5.93"
MAX_PUBLIC_BUDGET = 48
REST = ["tests/test_official_integration.py::" + n for n in (
    "test_create_user_is_identity_mapping_not_permission_storage",
    "test_inheritance_two_groups_and_multivalued_context",
    "test_wildcard_exact_deny_and_undefined",
    "test_weight_conflicts_follow_official_sibling_order_not_blanket_deny",
    "test_temporary_expiry_and_exact_revocation_have_no_python_stale_cache",
    "test_envsuperusers_reserved_group_rebuild_revokes_removed_members",
    "test_real_transport_disconnect_is_error_not_cached_allow")]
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
    ("test_official_safety_parent_target_requires_direct_owner_membership", 2),
    *[("test_official_safety_changed_unsupported_inheritance_first_stage[" + op + "-" + v + "]", 2)
      for op in ("add", "remove") for v in ("temporary", "false")],
    ("test_official_safety_unknown_session", 0))}
SECURITY = {"tests/test_editor_official_security.py::test_enabled_argument_and_group_membership_preflight": 5}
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
        first.bind(("127.0.0.1", 18080))
        second.bind(("127.0.0.1", 18081))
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
    """Integration only: actual attempt reservations, no write/test replay.

    Shared 429 cooldown applies to later DIFFERENT requests. Snapshot charges are
    reservations for possible JVM uploads, never asserted as JVM telemetry.
    """
    import aiohttp
    from urllib.parse import urlsplit
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
    pacing = cooldown_helper()
    cooldown = pacing.PublicCooldown.from_environment()
    observed = {"snapshot_requests": 0, "python_public_posts": 0, "retry_attempts": 0}
    request = aiohttp.ClientSession._request
    async def paced_request(self, method, url, *args, **kwargs):
        parts = urlsplit(str(url))
        public = parts.scheme == "https" and parts.hostname == "usercontent.luckperms.net"
        remaining = None
        if public and method.upper() == "POST":
            remaining = await cooldown.reserve("python_public_posts")
            observed["python_public_posts"] += 1
        self._retry_connection = False  # no transport-level automatic replay
        pending = request(self, method, url, *args, **kwargs)
        response = await pending if remaining is None else await pacing.run_until(pending, remaining)
        if response.status == 429:
            # All observed 429, including bridge/local responses. Never inspect or
            # publish raw bodies; a bridge-hidden upstream 429 needs typed proof.
            try:
                await cooldown.observe_429(response.headers.get("Retry-After"))
            except BaseException:
                response.release()
                raise
        return response
    create = EditorBridgeClient.create_session
    async def paced_create(self, *args, **kwargs):
        remaining = await cooldown.reserve("snapshot_reservations")
        observed["snapshot_requests"] += 1
        return await pacing.run_until(create(self, *args, **kwargs), remaining)
    aiohttp.ClientSession._request = paced_request
    EditorBridgeClient.create_session = paced_create
    return observed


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
                if managed["status"] != "PASS":
                    self.failed = True
        if report.failed or report.skipped or hasattr(report, "wasxfail"):
            self.failed = True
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
                 "--rootdir", str(ROOT), "-o", "asyncio_mode=auto", "-x", "-q", "--tb=no"]
    if collect:
        arguments += ["--collect-only"]
        # Collection still must exactly match; call evidence is not expected here.
        gate.pytest_sessionfinish = lambda session, exitstatus: None
    arguments += [str(ROOT / n.split("::")[0]) + "::" + n.split("::", 1)[1] for n in nodes]
    code = pytest.main(arguments, plugins=[gate])
    result = {"status": "PASS" if code == 0 else "INFRA_FAILURE" if gate.infrastructure_failure else "FAIL", "collected": sorted(gate.collected),
              "passed": sorted(gate.passed), "failures": gate.failure_evidence,
              "observed_python_only": observed, "collection_only": collect,
              "managed_results": gate.managed_results,
              "owned_cleanup": gate.owned_cleanup(collect)}
    print(PREFIX + json.dumps(result))
    return int(code)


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
            await asyncio.wait_for(service.start(), 450)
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
        # bounded worker cleanup before closing service/removing private roots.
        observer = asyncio.create_task(process.communicate())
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
        if process.returncode != 0 and result["status"] == "PASS":
            result["status"] = "INFRA_FAILURE"
        return result
    except BaseException as error:
        primary = error
        if isinstance(error, asyncio.CancelledError):
            raise
        result = {"status": "INFRA_FAILURE", "error_type": h.safe_error_type(error), "passed": [],
                  "stage": h.safe_stage(evidence.get("failure_stage", current_stage)), "owned_cleanup": "UNCONFIRMED"}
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
    report = {"status": "NOT_RUN", "scope": "LOCAL_E2E" if scope == "local" else
              "FULL_EDITOR_E2E" if scope == "full" else scope.upper(),
              "version": VERSION, "profile": "lp-5.5.93", "public_upload_upper_bound": reservation,
              "public_budget": budget, "collection_only": collect, "phases": [], "passed": []}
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
                return super().__exit__(*args)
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
            report["passed"] += result["passed"]
            report["public_attempt_budget"] = await public_scope.summary()
            if result["status"] != "PASS":
                report["status"] = result["status"]
                os.chdir(previous_cwd)
                return report
        os.chdir(previous_cwd)
    if report["status"] == "NOT_RUN":
        report["status"] = "COLLECTION_VERIFIED" if collect else "PASS"
        report["private_directory_cleanup"] = "PASS"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("local", "editor-core", "editor-safety", "editor-security", "full"), default="local")
    parser.add_argument("--public-budget", type=int, default=MAX_PUBLIC_BUDGET)
    parser.add_argument("--report", type=Path, default=Path("required-integration-report.json"))
    parser.add_argument("--collect-only", action="store_true")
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
    print(PREFIX + json.dumps(result))
    return 0 if result["status"] in {"PASS", "COLLECTION_VERIFIED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
