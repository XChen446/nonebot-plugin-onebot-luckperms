"""Opt-in bounded pressure on a newly owned ManagedStandalone, never external URLs.

OBLP_STRESS_ALLOW_WRITES=1 python scripts/stress-managed.py --duration 10
Optional OBLP_STRESS_CACHE: read-only SHA256-verified artifact cache.
Optional OBLP_STRESS_LIBS: only data/libs JARs copied to fresh private data.
REST checks and bridge /health only; no editor sessions/events/public uploads.
Shared-runner timings are informational, NOT a fixed performance acceptance gate.
The latest channel snapshots official inputs once, compiles a fresh CI-only bridge,
and activates that exact spec only in the parent-attested private child worker.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import importlib.util
import hashlib
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "OBLP_STRESS_RESULT="


def bridge_helper():
    return candidate_helper().source_module("_oblp_stress_test_bridge", "test-only-bridge.py")


def candidate_helper():
    """Load CI-only snapshot tooling without plugin initialization."""
    name = '_oblp_stress_candidate'
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts/ci-candidate.py')
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def prepare_latest_worker(directory, report):
    """Resolve once in parent; transfer fixed prepared bytes to its marked worker."""
    helper = candidate_helper()
    output = directory / 'candidate-output'
    output.mkdir(mode=0o700)
    report['candidate_stage'] = 'DISCOVERY'
    snapshot = helper.discover_latest()
    report['candidate_stage'] = 'PREPARE'
    prepared, spec, evidence = helper.prepare_candidate(directory / 'candidate-cache', snapshot)
    report.update(candidate_stage='COMPILE', channel='latest', resolved_version=spec.version,
                  candidate_preparation=evidence)
    try:
        fresh, build = helper.build_candidate(prepared, output, spec.version)
    except BaseException as error:
        # Only the shared build API's typed stage is authoritative. Never parse
        # arbitrary exception text or old logs to classify candidate failures.
        report['candidate_stage'] = 'ABI' if getattr(error, 'stage', None) == 'ABI' else 'COMPILE'
        raise
    report.update(candidate_stage='PREPARED', candidate_build=build)
    manifest = directory / 'candidate.json'
    shutil.copyfile(prepared / 'candidate.json', manifest)
    return {
        'OBLP_STRESS_CANDIDATE': str(manifest),
        'OBLP_CI_CANDIDATE_SHA256': hashlib.sha256(manifest.read_bytes()).hexdigest(),
        'OBLP_STRESS_CANDIDATE_PREPARED': str(prepared),
        'OBLP_STRESS_CANDIDATE_BRIDGE': str(fresh),
        'OBLP_STRESS_CANDIDATE_BRIDGE_SHA256': hashlib.sha256(fresh.read_bytes()).hexdigest(),
    }


class Stopped(RuntimeError):
    pass


def safe_reason(error):
    """Exact local literal -> enum. Never emit arbitrary exception text/logs."""
    reasons = {
        "Managed data directory belongs to another version": "managed_version_marker_mismatch",
        "Refusing to adopt existing unmarked LuckPerms data": "unmarked_nonempty_data",
        "Unknown files in managed extensions directory": "unexpected_extension_files",
        "Managed paths must not contain symlinks or reparse points": "path_link_or_reparse",
        "Managed health authentication/status failed": "health_auth_or_http_status",
        "Malformed managed health response": "health_schema_invalid",
        "Bridge runtime version/profile mismatch": "bridge_health_profile_mismatch",
        "Owned Standalone exited before readiness": "owned_jvm_exited_before_readiness",
        "Owned Standalone exited during readiness": "owned_jvm_exited_during_readiness",
        "REST extension changed after cache validation": "rest_artifact_changed",
        "Bridge Release resource is missing or failed integrity validation": "release_bridge_integrity",
        "Bridge JAR is invalid or contains LuckPerms": "release_bridge_invalid",
        "Could not start managed process": "owned_jvm_spawn_failed",
        "Could not start managed process within deadline": "owned_jvm_spawn_deadline",
        "Managed startup cleanup is still pending": "startup_cleanup_pending",
        "Managed process cleanup is still pending": "process_cleanup_pending",
    }
    return reasons.get(str(error), "timeout" if isinstance(error, asyncio.TimeoutError) else "unclassified_local_failure")


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    def bounded(low, high):
        def parse(value):
            number = int(value)
            if not low <= number <= high:
                raise argparse.ArgumentTypeError(f"must be {low}..{high}")
            return number
        return parse
    result.add_argument("--duration", type=bounded(1, 60), default=10)
    result.add_argument("--concurrency", type=bounded(1, 32), default=4)
    result.add_argument("--max-requests", type=bounded(1, 5000), default=500)
    result.add_argument("--lifecycle-loops", type=bounded(1, 2), default=1)
    result.add_argument("--version", choices=("5.5.15", "5.5.93", "latest"), default="latest")
    result.add_argument("--report", type=Path, default=Path("stress-report.json"))
    result.add_argument("--bridge-build", type=Path, help="Explicit test-only exact-two source build receipt for pinned channels")
    result.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    return result


def child_environment(directory):
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "JAVA_HOME", "LANG", "LC_ALL", "GH_TOKEN",
               # Same reason as test-managed.py: artifact downloads follow an
               # environment proxy, so the worker needs the parent's selection.
               "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
               "OBLP_STRESS_ALLOW_WRITES", "OBLP_STRESS_CACHE", "OBLP_STRESS_LIBS", "OBLP_STRESS_JAVA"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update(HOME=str(directory), USERPROFILE=str(directory), TEMP=str(directory), TMP=str(directory),
               XDG_DATA_HOME=str(directory / "data-home"), XDG_CACHE_HOME=str(directory / "cache-home"),
               XDG_CONFIG_HOME=str(directory / "config-home"), PYTHONPATH=str(ROOT),
               PYTHONDONTWRITEBYTECODE="1", JAVA_TOOL_OPTIONS="-Xmx256m -XX:ActiveProcessorCount=2")
    return env


class Meter:
    """Request budget covers setup/oracles/load, never provisioning or cleanup.

    Measurement starts only after the owner is ready. Each pressure segment arms
    its own deadline; non-pressure correctness calls retain a five-second limit.
    """
    def __init__(self, maximum, deadline=None):
        self.maximum, self.deadline = maximum, deadline
        self.count = self.success = self.errors = self.active = self.peak_active = 0
        self.latencies = []
        self.operations = Counter()
        self.stop_reason = None
        self.started = None
        self.measured_seconds = 0.0

    def start(self):
        if self.started is not None:
            raise RuntimeError("Measurement already running")
        self.started = time.monotonic()

    def stop(self):
        if self.started is not None:
            self.measured_seconds += max(0, time.monotonic() - self.started)
            self.started = None
        self.deadline = None

    async def call(self, label, operation, *, write=False):
        if self.stop_reason or self.count >= self.maximum or self.deadline is not None and time.monotonic() >= self.deadline:
            raise Stopped(self.stop_reason or "budget_or_deadline")
        self.count += 1
        self.operations[label] += 1
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        started = time.monotonic()
        try:
            timeout = 5 if self.deadline is None else min(5, max(.001, self.deadline - started))
            value = await asyncio.wait_for(operation(), timeout)
            if write and (isinstance(value, dict) and value.get("status") == "unknown" or
                          isinstance(value, list) and any(isinstance(item, dict) and item.get("result") == "unknown" for item in value)):
                self.stop_reason = "node_operation_unknown"
                raise Stopped(self.stop_reason)
            self.success += 1
            return value
        except BaseException as error:
            self.errors += 1
            if getattr(error, "status", None) == 429:
                self.stop_reason = "http_429_stop_no_retry"
            elif write:
                self.stop_reason = self.stop_reason or "write_outcome_unknown_stop_no_retry"
            elif not isinstance(error, asyncio.CancelledError):
                self.stop_reason = self.stop_reason or "request_error_stop_no_retry"
            raise
        finally:
            self.active -= 1
            self.latencies.append((time.monotonic() - started) * 1000)

    def summary(self, elapsed):
        ordered = sorted(self.latencies)
        def percentile(p):
            return round(ordered[max(0, math.ceil(len(ordered) * p) - 1)], 3) if ordered else None
        return {"request_count": self.count, "success_count": self.success, "error_count": self.errors,
                "operations": dict(self.operations),
                "endpoint_counts": {"POST /user": self.operations["create_private_user"],
                    "POST /user/{private-id}/permission-check": self.operations["permission_check"] + self.operations["permission_check_pressure"],
                    "GET /user/{private-id}/nodes": self.operations["node_readback"],
                    "PATCH /user/{private-id}/nodes": self.operations["add_nodes"],
                    "DELETE /user/{private-id}/nodes": self.operations["remove_nodes"],
                    "bridge GET /health": self.operations["bridge_health"]}, "latency_ms": {"p50": percentile(.50), "p95": percentile(.95), "p99": percentile(.99)},
                "throughput_requests_per_second": round(self.count / elapsed, 3) if elapsed > 0 else None,
                "throughput_scope": "all measured requests / measured phase wall time; informational",
                "stop_reason": self.stop_reason, "harness_peak_in_flight": self.peak_active}


async def pressure(meter, operations, duration, concurrency, reserve):
    """At most concurrency worker tasks; evenly paced admission, no giant queue."""
    start = time.monotonic()
    end = start + duration if meter.deadline is None else min(start + duration, meter.deadline)
    previous_deadline = meter.deadline
    meter.deadline = end
    available = max(0, meter.maximum - meter.count - reserve)
    interval = duration / max(1, available)
    next_index = 0
    lock = asyncio.Lock()
    async def worker():
        nonlocal next_index
        while True:
            async with lock:
                if meter.stop_reason or next_index >= available:
                    return
                index = next_index
                next_index += 1
            scheduled = start + index * interval
            await asyncio.sleep(max(0, scheduled - time.monotonic()))
            if meter.stop_reason or time.monotonic() >= end:
                return
            label, operation = operations[index % len(operations)]
            try:
                await meter.call(label, operation)
            except Exception:
                return
    try:
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        return time.monotonic() - start
    finally:
        meter.deadline = previous_deadline


def process_resources(pid):
    """Kernel sampled high-water RSS, not invented CPU/queue measurements."""
    try:
        lines = Path(f"/proc/{pid}/status").read_text().splitlines()
        values = dict(line.split(":", 1) for line in lines if ":" in line)
        return {"source": "Linux /proc/PID/status VmHWM", "peak_rss_kib": int(values["VmHWM"].split()[0]),
                "cpu": "not_available"}
    except (OSError, KeyError, ValueError):
        return {"source": "not_available", "peak_rss_kib": None, "cpu": "not_available"}


async def prepare(directory, version, report):
    from nonebot_plugin_onebot_luckperms.standalone.runtime import _reject_links
    from nonebot_plugin_onebot_luckperms.standalone.cache import verify_cached_artifact
    from nonebot_plugin_onebot_luckperms.standalone.versions import resolve_version
    if version == 'latest':
        helper = candidate_helper()
        source = Path(os.environ['OBLP_STRESS_CANDIDATE_PREPARED'])
        spec = helper.read_candidate(os.environ['OBLP_STRESS_CANDIDATE'], source, live=True)
        candidate_cache, candidate_libs = source / 'artifacts', source / 'libs'
        report['channel'] = 'latest'
        report['candidate_snapshot'] = json.loads(Path(os.environ['OBLP_STRESS_CANDIDATE']).read_text('utf-8'))['snapshot']
    else:
        spec = resolve_version(version)
        candidate_cache = candidate_libs = None
    cache, data = directory / "artifacts", directory / "managed"
    cache.mkdir()
    if source := candidate_cache or os.environ.get("OBLP_STRESS_CACHE"):
        source = Path(os.path.abspath(source))
        _reject_links(source)
        for pin in (spec.standalone, spec.rest):
            jar = source / (pin.sha256 + ".jar")
            if not await verify_cached_artifact(jar, pin):
                raise RuntimeError("Supplied cache invalid; no download fallback")
            shutil.copyfile(jar, cache / jar.name)
        report["artifact_cache"] = "verified SHA256 copies; source read-only"
    else:
        report["artifact_cache"] = "cold official pinned downloads permitted, not pressure traffic"
    if source := candidate_libs or os.environ.get("OBLP_STRESS_LIBS"):
        source = Path(os.path.abspath(source))
        _reject_links(source)
        jars = list(source.iterdir())
        if source.name != "libs" or not jars or any(not p.is_file() or p.is_symlink() or p.suffix != ".jar" for p in jars):
            raise RuntimeError("Warm source must contain only official libs JARs")
        target = data / "data" / "libs"
        target.mkdir(parents=True, mode=0o700)
        for jar in jars:
            shutil.copyfile(jar, target / jar.name)
        (data / ".managed-version").write_text(spec.version, encoding="ascii")
        report["dependencies"] = "warm supplied official libs; not cold dependency acceptance"
    else:
        report["dependencies"] = "cold official library downloads permitted"
    report["resolved_version"] = spec.version
    return data, cache


async def closed(owner, urls):
    from urllib.parse import urlsplit
    await owner.close()
    process = owner._process
    if process is not None:
        await asyncio.wait_for(process.wait_closed(), 10)
        assert not process.alive and process.returncode is not None
    assert owner.state == "closed" and (owner._lease is None or owner._lease.file is None)
    for url in urls:
        if not url:
            continue
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", urlsplit(url).port), 1)
        except OSError:
            continue
        writer.close()
        await writer.wait_closed()
        raise AssertionError("Owned port still open")


async def cycle(args, directory, report, meter):
    from nonebot_plugin_onebot_luckperms.config import OBLPConfig
    from nonebot_plugin_onebot_luckperms.standalone.runtime import ManagedStandalone
    from nonebot_plugin_onebot_luckperms.backend.client import LuckPermsClient
    from nonebot_plugin_onebot_luckperms.backend.models import PermissionNode, QueryOptions
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient

    report["phase"] = "version_private_cache_and_libs"
    data, cache = await prepare(directory, args.version, report)
    class ObservedStandalone(ManagedStandalone):
        async def _health(self, session, url, key):
            # Observe the existing authenticated readiness request only. Never
            # add requests, emit URLs/headers/body, or change status acceptance.
            label = 'rest' if url == self._rest_url else 'bridge'
            class ObservedSession:
                def get(self, *args, **kwargs):
                    request = session.get(*args, **kwargs)
                    class Context:
                        async def __aenter__(self):
                            response = await request.__aenter__()
                            observations = report.setdefault('health_observations', [])
                            if len(observations) < 200:
                                observations.append({'endpoint': label, 'status': response.status})
                            return response
                        async def __aexit__(self, *exc):
                            return await request.__aexit__(*exc)
                    return Context()
            return await super()._health(ObservedSession(), url, key)
    owner = ObservedStandalone(OBLPConfig(oblp_standalone_version=report['resolved_version'] if args.version == 'latest' else args.version, oblp_java_command=os.environ.get("OBLP_STRESS_JAVA", "java"),
        oblp_standalone_startup_timeout=180, oblp_standalone_shutdown_timeout=5), data_dir=data, cache_dir=cache)
    client = bridge = None
    urls = ()
    measured_before = meter.measured_seconds
    try:
        report["phase"] = "owner_start"
        # Download provisioning cannot spend or be cancelled by pressure time.
        provision_started = time.monotonic()
        await owner.start()
        report["provisioning_seconds"] = round(time.monotonic() - provision_started, 3)
        report["phase"] = "rest_bridge_ready"
        urls = (owner.rest_url, owner.bridge_url)
        report["owned_pid"] = owner._process.pid
        client = LuckPermsClient(owner.rest_url, owner.rest_api_key, timeout=5)
        bridge = EditorBridgeClient(owner.bridge_url, owner.bridge_key, timeout=5)
        await client.start()
        await bridge.start()
        meter.start()  # Ready-phase measurement excludes download/owner cleanup.
        user, other = str(uuid4()), str(uuid4())
        prefix = "oblp.stress." + uuid4().hex
        options = QueryOptions()
        expected = {}
        async def expect(subject, key, result):
            decision = await meter.call("permission_check", lambda: client.check(subject, key, options))
            assert decision.result == result and decision.allowed is (result == "true")
        async def oracle():
            stored = await meter.call("node_readback", lambda: client.get_nodes("user", user))
            changed = [n for n in stored if n.key.startswith(prefix)]
            actual = {n.key: n.value for n in changed}
            assert len(changed) == len(expected) and actual == expected, "Complete changed-node oracle mismatch"
            assert all(n.expiry is None and n.contexts.is_empty() for n in changed)
            for key, value in expected.items():
                await expect(user, key, "true" if value else "false")
                await expect(other, key, "undefined")
        # Always a read-only central-client check, even when budget cannot fit writes.
        await expect(user, prefix + ".absent", "undefined")
        # Full setup + two complete oracles + final oracle must fit before writes.
        if meter.maximum - meter.count < 34:
            raise AssertionError("Insufficient request budget for complete correctness oracle")
        for subject in (user, other):
            saved = await meter.call("create_private_user", lambda subject=subject: client.create_user(subject, "s" + uuid4().hex[:14]), write=True)
            assert "CLEAN_INSERT" in saved["outcomes"]
        key = prefix + ".revocation"
        await meter.call("add_nodes", lambda: client.add_nodes("user", user, [PermissionNode(key)]), write=True)
        expected[key] = True
        await oracle()
        stored = await meter.call("node_readback", lambda: client.get_nodes("user", user))
        exact = [n for n in stored if n.key == key]
        assert len(exact) == 1
        await meter.call("remove_nodes", lambda: client.remove_nodes("user", user, exact), write=True)
        expected.clear()
        await oracle()
        # Known explicit deny proves true -> false, not merely undefined.
        rng = random.Random(uuid4().int)
        nodes = [PermissionNode(key, False)] + [PermissionNode(prefix + f".random{i}", bool(rng.getrandbits(1))) for i in range(3)]
        await meter.call("add_nodes", lambda: client.add_nodes("user", user, nodes), write=True)
        expected.update((n.key, n.value) for n in nodes)
        await oracle()
        report["revocation_true_to_false"] = "PASS"
        report["cross_subject_isolation"] = "PASS"
        report["changed_nodes"] = len(expected)
        async def health():
            value = (await candidate_helper().candidate_health(bridge, report['resolved_version'])
                     if args.version == 'latest' else await bridge.health())
            assert value["healthy"] is True and value["luckPermsVersion"] == report["resolved_version"]
            return value
        operations = [("bridge_health", health)]
        for permission, value in expected.items():
            async def check(permission=permission, value=value):
                decision = await client.check(user, permission, options)
                assert decision.result == ("true" if value else "false")
                return decision
            operations.append(("permission_check_pressure", check))
        # Global pressure duration is split across lifecycle loops; future cycles
        # keep enough request budget to complete all their setup/oracle checks.
        report["pressure_seconds"] = round(await pressure(
            meter, operations, args.duration / args.lifecycle_loops, args.concurrency,
            reserve=1 + 2 * len(expected) + getattr(args, "remaining_cycles", 0) * 35), 3)
        if meter.stop_reason:
            raise Stopped(meter.stop_reason)
        await oracle()
        report["all_changed_nodes_final_oracle"] = "PASS"
        report["process_resources"] = process_resources(owner._process.pid)
        report["phase"] = "complete"
    except BaseException as error:
        report["primary_error_type"] = type(error).__name__
        report["primary_error_reason"] = safe_reason(error)
        process = owner._process
        report["owned_process_created"] = process is not None
        report["owned_process_spawned"] = process is not None and process.pid is not None
        raise
    finally:
        meter.stop()  # Suspend measurement before cleanup and next provisioning.
        report["measured_seconds"] = round(meter.measured_seconds - measured_before, 3)
        # No delete/replay after unknown writes: close owner, discard private DB.
        try:
            if client:
                await client.close()
            if bridge:
                await bridge.close()
        finally:
            try:
                await closed(owner, urls or (owner._rest_url, owner._bridge_url))
                report["finally_pid_reaped_ports_closed_lease_released"] = "PASS"
            except BaseException as error:
                report["finally_pid_reaped_ports_closed_lease_released"] = "FAIL"
                report["cleanup_error_type"] = type(error).__name__
                raise


def bootstrap(directory):
    # Reuse isolation-only bootstrap, NOT acceptance/editor routines.
    spec = importlib.util.spec_from_file_location("_managed_isolation", ROOT / "scripts/test-managed.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.bootstrap(directory)


def worker(args):
    report = {"status": "PASS", "scope": "owned local REST permission checks + bridge health; NOT full socket/editor pressure",
              "public_events": 0, "public_editor_requests": 0, "external_url_inputs": "not_supported",
              "request_count_scope": "central client operations; runtime readiness/provisioning IO excluded, no pressure to public services",
              "queue": "not_available: bridge queue has no direct metric",
              "local_admission": "bounded harness workers only; fake tests are not E2E", "cycles": [],
              "limits": {"duration": args.duration, "concurrency": args.concurrency, "max_requests": args.max_requests,
                         "lifecycle_loops": args.lifecycle_loops}, "performance_gate": "none; shared-runner informational baseline"}
    started = time.monotonic()
    meter = Meter(args.max_requests)  # No preparation/download deadline.
    try:
        if os.environ.get("OBLP_STRESS_ALLOW_WRITES") != "1":
            raise PermissionError("Explicit authorization missing")
        directory = Path.cwd().resolve()
        # Hidden worker is not a user-directory write entry point. Parent creates
        # a fresh private marker and passes its random token only to this child.
        token = os.environ.get("OBLP_STRESS_WORKER_TOKEN", "")
        marker = directory / ".oblp-stress-worker"
        # HOME points at the isolated child root; never use it to derive a new
        # user data root. The marker is created only by the parent launcher.
        if (len(token) != 32 or directory.parent.name != "oblp-stress"
                or not directory.name.startswith('ci-runtime-oblp-stress-' if args.version == 'latest' else 'oblp-stress-') or marker.is_symlink()
                or not marker.is_file() or marker.read_text("ascii") != token):
            raise PermissionError("Worker private root contract missing")
        bootstrap(directory)
        async def run():
            for index in range(args.lifecycle_loops):
                root = directory / f"cycle-{index}"
                root.mkdir(mode=0o700)
                item = {}
                report["cycles"].append(item)
                args.remaining_cycles = args.lifecycle_loops - index - 1
                await cycle(args, root, item, meter)
        if args.version == 'latest':
            fresh = Path(os.environ['OBLP_STRESS_CANDIDATE_BRIDGE'])
            expected = os.environ.get('OBLP_STRESS_CANDIDATE_BRIDGE_SHA256', '')
            if (fresh.is_symlink() or len(expected) != 64 or fresh.exists() and (not fresh.is_file()
                    or fresh.stat().st_size > 8 * 1024 * 1024 or hashlib.sha256(fresh.read_bytes()).hexdigest() != expected)):
                raise ValueError('Candidate fresh bridge parent attestation mismatch')
            report['expected_bridge_sha256'] = expected
            if fresh.exists():
                report['tested_bridge_sha256'] = expected
        activation = (candidate_helper().activate_candidate(
            os.environ['OBLP_STRESS_CANDIDATE'], os.environ['OBLP_STRESS_CANDIDATE_PREPARED'],
            os.environ['OBLP_STRESS_CANDIDATE_BRIDGE']) if args.version == 'latest' else bridge_helper().activate(args.version))
        with activation:
            asyncio.run(run())
    except BaseException as error:
        cleanup_failed = any(item.get("finally_pid_reaped_ports_closed_lease_released") == "FAIL" for item in report["cycles"])
        report["status"] = "FAIL" if isinstance(error, (AssertionError, PermissionError, Stopped, ValueError)) or meter.errors or cleanup_failed else "INFRA_FAILURE"
        report["error_type"] = type(error).__name__
    report.update(meter.summary(meter.measured_seconds))
    report["measured_seconds"] = round(meter.measured_seconds, 3)
    report["worker_wall_seconds"] = round(time.monotonic() - started, 3)
    report["pressure_seconds"] = round(sum(item.get("pressure_seconds", 0) for item in report["cycles"]), 3)
    report["throughput_scope"] = "all measured requests / owner-ready phase wall time; provisioning and cleanup excluded; informational"
    print(PREFIX + json.dumps(report, allow_nan=False))
    return 0 if report["status"] == "PASS" else 1


def main():
    args = parser().parse_args()
    if args.worker:
        if args.bridge_build:
            raise ValueError("Worker only accepts marked parent bridge transfer")
        return worker(args)
    if os.environ.get("OBLP_STRESS_ALLOW_WRITES") != "1":
        result = {"status": "FAIL", "error_type": "MissingExplicitWriteAuthorization", "request_count": 0}
    else:
        result = {"status": "INFRA_FAILURE", "error_type": "WorkerNotStarted"}
        temporary = None
        preparation = {}
        try:
            if args.bridge_build and args.version == "latest":
                raise ValueError("Latest candidate builds its own exact source profile; pinned receipt cannot override it")
            bridge_env = bridge_helper().environment(args.bridge_build) if args.bridge_build else {}
            home = Path("D:/.cache/oblp-stress") if os.name == "nt" else Path.home() / ".cache" / "oblp-stress"
            home.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = tempfile.TemporaryDirectory(prefix='ci-runtime-oblp-stress-' if args.version == 'latest' else 'oblp-stress-', dir=home)
            directory = Path(temporary.name).resolve()
            directory.chmod(0o700)
            token = uuid4().hex
            (directory / ".oblp-stress-worker").write_text(token, encoding="ascii")
            env = child_environment(directory)
            env.update(bridge_env)
            if args.version == 'latest':
                # Do not accept caller-supplied candidate paths through environment.
                # Parent prepares in its own fresh private root before spawning.
                preparation_started = time.monotonic()
                try:
                    env.update(prepare_latest_worker(directory, preparation))
                finally:
                    preparation['candidate_preparation_seconds'] = round(time.monotonic() - preparation_started, 3)
                (directory / '.ci-runtime-owner').write_text(token, encoding='ascii')
                env['OBLP_CI_WORKER_TOKEN'] = token
                env['OBLP_CI_WORKER_ROOT'] = str(directory)
            env["OBLP_STRESS_WORKER_TOKEN"] = token
            command = [sys.executable, str(Path(__file__).resolve()), "--worker", "--duration", str(args.duration),
                       "--concurrency", str(args.concurrency), "--max-requests", str(args.max_requests),
                       "--lifecycle-loops", str(args.lifecycle_loops), "--version", args.version]
            completed = subprocess.run(command, cwd=directory, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
            lines = [line[len(PREFIX):] for line in completed.stdout.splitlines() if line.startswith(PREFIX)]
            result = json.loads(lines[0]) if len(lines) == 1 else {"status": "INFRA_FAILURE", "error_type": "MissingWorkerReport"}
            if not isinstance(result, dict) or result.get("status") not in {"PASS", "FAIL", "INFRA_FAILURE"}:
                result = {"status": "INFRA_FAILURE", "error_type": "InvalidWorkerReport"}
            result.update(preparation)
            if completed.returncode and result.get("status") == "PASS":
                result.update(status="FAIL", error_type="WorkerExitMismatch")
        except BaseException as error:
            result = {"status": "FAIL" if args.version == 'latest' else "INFRA_FAILURE", "error_type": type(error).__name__}
            result.update(preparation)
        finally:
            try:
                if temporary is not None:
                    temporary.cleanup()
                result["private_directory_cleanup"] = "PASS" if temporary else "NOT_CREATED"
            except BaseException as error:
                result.update(status="FAIL", private_directory_cleanup="FAIL", cleanup_error_type=type(error).__name__)
    args.report.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(PREFIX + json.dumps(result, allow_nan=False))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
