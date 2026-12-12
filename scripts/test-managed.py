"""Opt-in real managed JVM acceptance, never an external-server attachment.

Run with the project's Python (test extras installed):
  OBLP_MANAGED_INTEGRATION_ALLOW_WRITES=1 OBLP_REQUIRE_REAL_TESTS=1 python scripts/test-managed.py
Optional OBLP_MANAGED_TEST_CACHE supplies an already verified artifact cache.
Optional OBLP_MANAGED_TEST_LIBS supplies ONLY official data/libs from a previous
managed boot; it is copied into a new marked private root (warm dependencies,
NOT a cold dependency-download acceptance). No database/config is adopted.
Manual editor acceptance uses one session, realtime=False, at most two public
uploads (snapshot by the bridge + proposal here); failures are actualBlocked,
not skips or passes. No editor URLs, session codes or credentials are reported.
"""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping
import gzip
import importlib.util
import json
import math
import os
from pathlib import Path
from contextlib import nullcontext
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
RESULT_PREFIX = "OBLP_MANAGED_RESULT="
MAX_RESULT_BYTES = 65536
STAGES = ("provision", "startup", "behavior", "shutdown", "restart", "cleanup")
ERROR_TYPES = frozenset({"AssertionError", "RuntimeError", "ValueError", "TypeError", "OSError",
    "PermissionError", "FileNotFoundError", "TimeoutError", "CancelledError", "UnicodeError",
    "RecursionError", "ManagedStandaloneError", "_ManagedNotReady", "ManagedProcessError",
    "JavaVersionError", "ArtifactError", "BridgeResourceError", "BackendError", "BackendHTTPError",
    "BackendProtocolError", "BridgeError", "BridgeHTTPError", "BridgeProtocolError",
    "ClientError", "ClientConnectionError", "ClientConnectorError", "ClientPayloadError",
    "ServerDisconnectedError", "ServerTimeoutError", "CooldownStop", "ReadRetryExhausted",
    "UnexpectedError", "InvalidManagedResult", "ObserverError", "PublicServiceBlocked"})
PASS_FIELDS = frozenset({"unknown_version_before_download_java_directory_io", "official_rest_bridge_profile",
    "permission_set_revoke_context_inheritance_raw_readback", "repeated_start_no_extra_process",
    "second_owned_cycle_no_extra_process", "shutdown_publication_clear_pid_reaped_ports_closed",
    "manual_apply_readback_replay"})
CLEANUP_REASONS = frozenset({"retained_root_cleanup_not_settled", "retained_root_cleanup_failed"})
BRIDGE_ABSENT_REASONS = frozenset({
    "compatibility", "unavailable", "transport", "http", "protocol",
    "filesystem", "configuration", "integrity", "degraded",
})


def bridge_helper():
    name = "_oblp_managed_test_bridge"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts/test-only-bridge.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def diagnostics_helper():
    name = "_oblp_ci_startup_diagnostics"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts/startup-diagnostics.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def safe_error_type(value):
    # Class syntax alone is unsafe: an attacker can encode a secret in a name.
    name = value if isinstance(value, str) else type(value).__name__
    return name if name in ERROR_TYPES else "UnexpectedError"


def safe_stage(value):
    return {"PROVISIONING": "provision", "STARTUP": "startup"}.get(value, value) if isinstance(value, str) else None


def _count(value, maximum=10**12):
    return type(value) is int and 0 <= value <= maximum


def safe_diagnostic(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid diagnostic structure")
    diag = diagnostics_helper()
    result = {"source": "JVM stream observation"}
    if _count(value.get("pid")):
        result["pid"] = value["pid"]
    for key in ("stdout", "stderr"):
        stream = value.get(key)
        if stream is None:
            result[key] = None
            continue
        if not isinstance(stream, dict):
            raise ValueError("Invalid diagnostic stream")
        sink = diag.StreamEvidence()
        for name in stream.get("recognized_classes", [])[:diag.CLASS_LIMIT]:
            if isinstance(name, str) and len(name) <= diag.LINE_LIMIT:
                sink.extend((name + "\n").encode())
        for frame in stream.get("frames", [])[:diag.FRAME_LIMIT]:
            if isinstance(frame, dict) and all(isinstance(frame.get(k), str) and len(frame[k]) <= 256
                    for k in ("class", "method", "file")) and _count(frame.get("line"), 999999):
                sink.extend((f'\tat {frame["class"]}.{frame["method"]}({frame["file"]}:{frame["line"]})\n').encode())
        selected = sink.snapshot()
        result[key] = {"recognized_classes": selected["recognized_classes"], "frames": selected["frames"]}
        for field in ("event_count", "bytes_received", "bytes_dropped", "truncated_lines", "events_evicted"):
            if _count(stream.get(field)):
                result[key][field] = stream[field]
        if type(stream.get("partial_line_discarded")) is bool:
            result[key]["partial_line_discarded"] = stream["partial_line_discarded"]
        if stream.get("observer_failure_class") is not None:
            result[key]["observer_failure_class"] = safe_error_type(stream["observer_failure_class"])
        if isinstance(stream.get("logging_signals"), list):
            result[key]["logging_signals"] = [signal for signal in stream["logging_signals"][:3]
                if signal in {"SLF4J_BINDER_MISSING", "NOP_LOGGER_ACTIVE", "SLF4J_PROVIDER_MISSING"}]
    observations = value.get("health_observations", [])
    if not isinstance(observations, list):
        raise ValueError("Invalid health observation structure")
    result["health_observations"] = []
    for observation in observations[:200]:
        if isinstance(observation, dict) and observation.get("endpoint") in {"rest", "bridge"}:
            selected = {"endpoint": observation["endpoint"]}
            for field in ("status", "elapsed_ms", "observed_at_ms"):
                limit = 599 if field == "status" else 10**12
                if _count(observation.get(field), limit):
                    selected[field] = observation[field]
            result["health_observations"].append(selected)
    if value.get("fault") is not None:
        from nonebot_plugin_onebot_luckperms.faults import Fault
        fault = value["fault"]
        if not isinstance(fault, dict) or set(fault) != {"category", "phase", "source", "status", "attempts", "requests"}:
            raise ValueError("Invalid fault diagnostic")
        checked = Fault(**fault)
        result["fault"] = {"category": checked.category, "phase": checked.phase, "source": checked.source,
                           "status": checked.status, "attempts": checked.attempts, "requests": checked.requests}
    if safe_stage(value.get("failure_stage")) in STAGES:
        result["failure_stage"] = safe_stage(value["failure_stage"])
    if isinstance(value.get("cleanup_errors"), list):
        result["cleanup_errors"] = [safe_error_type(error) for error in value["cleanup_errors"][:32]]
    if value.get("failure_class") is not None:
        result["failure_class"] = safe_error_type(value["failure_class"])
    if value.get("coverage") in {"DIAGNOSTIC_EVENTS_CAPTURED", "NO_MATCHING_TRACE", "NO_PROCESS_OBSERVED"}:
        result["coverage"] = value["coverage"]
    return result


def sanitize_managed_result(value):
    try:
        return _sanitize_managed_result(value)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return {"status": "FAIL", "error_type": "InvalidManagedResult", "reasons": ["DIAGNOSTIC_INVALID"]}


def _sanitize_managed_result(value):
    """Strict transport projection, preserving the original acceptance fields."""
    invalid = {"status": "FAIL", "error_type": "InvalidManagedResult", "reasons": ["DIAGNOSTIC_INVALID"]}
    if not isinstance(value, dict) or value.get("mode") not in {"unknown", "lifecycle", "editor"} or value.get("status") not in {"PASS", "FAIL", "actualBlocked"}:
        return invalid
    result = {"mode": value["mode"], "status": value["status"]}
    if value.get("reasons") == ["DIAGNOSTIC_INVALID"]:
        result["reasons"] = ["DIAGNOSTIC_INVALID"]
    for field in PASS_FIELDS:
        if value.get(field) == "PASS":
            result[field] = "PASS"
    # The bridge scope is tri-state: verified, or explicitly not verified because
    # no extension was provisioned. An unverified editor must never be projected
    # as a pass, and the reason travels with it.
    if value.get("official_rest_bridge_profile") == "NOT_VERIFIED":
        result["official_rest_bridge_profile"] = "NOT_VERIFIED"
        reason = value.get("editor_bridge_absent_reason")
        if isinstance(reason, str) and reason in BRIDGE_ABSENT_REASONS:
            result["editor_bridge_absent_reason"] = reason
    for field in ("java_major", "managed_jvm_launches", "retained_root_cleanup_pending", "warm_library_count"):
        if _count(value.get(field), 100000):
            result[field] = value[field]
    if type(value.get("startup_seconds")) in (int, float) and 0 <= value["startup_seconds"] <= 1000 and math.isfinite(value["startup_seconds"]):
        result["startup_seconds"] = value["startup_seconds"]
    for field in ("stage", "blocked_stage"):
        if value.get(field) in (*STAGES, "create_session_snapshot_upload", "proposal_upload", "apply", "replay"):
            result[field] = value[field]
    if "error_type" in value:
        if not isinstance(value["error_type"], str):
            return invalid
        result["error_type"] = safe_error_type(value["error_type"])
    if _count(value.get("http_status"), 599):
        result["http_status"] = value["http_status"]
    if value.get("finally_all_owned_resources_closed") in {"PASS", "UNCONFIRMED", "NOT_RUN"}:
        result["finally_all_owned_resources_closed"] = value["finally_all_owned_resources_closed"]
    errors = value.get("cleanup_errors", [])
    if isinstance(errors, list):
        result["cleanup_errors"] = [e if isinstance(e, str) and e in CLEANUP_REASONS else safe_error_type(e) for e in errors[:32]]
    try:
        cycles = value.get("cycles", [])
        if not isinstance(cycles, list):
            return invalid
        result["cycles"] = []
        for cycle in cycles[:2]:
            if not isinstance(cycle, dict):
                return invalid
            selected = {"cycle": len(result["cycles"]) + 1}
            if cycle.get("stage") in STAGES:
                selected["stage"] = cycle["stage"]
            if cycle.get("status") in {"PASS", "FAIL", "actualBlocked"}:
                selected["status"] = cycle["status"]
            if cycle.get("cleanup") in {"PASS", "NOT_STARTED", "UNCONFIRMED"}:
                selected["cleanup"] = cycle["cleanup"]
            selected["stages"] = {stage: cycle.get("stages", {}).get(stage, "NOT_RUN")
                if cycle.get("stages", {}).get(stage) in {"PASS", "FAIL", "NOT_RUN"} else "NOT_RUN" for stage in STAGES}
            if "diagnostic" in cycle:
                selected["diagnostic"] = safe_diagnostic(cycle["diagnostic"])
            result["cycles"].append(selected)
    except (ValueError, TypeError, KeyError, AttributeError):
        return invalid
    if "public_warning" in value:
        warning = value["public_warning"]
        if not isinstance(warning, Mapping) or set(warning) != {"reason", "http_status"}:
            return invalid
        http_status = warning["http_status"]
        if type(http_status) is not int or http_status not in {429, 502, 503, 504}:
            return invalid
        reason = "PUBLIC_RATE_LIMIT_429" if http_status == 429 else "PUBLIC_SERVICE_UNAVAILABLE"
        if type(warning["reason"]) is not str or warning["reason"] != reason:
            return invalid
        if (value["mode"] != "editor" or value["status"] != "actualBlocked"
                or value.get("stage") != "behavior"
                or value.get("blocked_stage") != "proposal_upload"
                or value.get("error_type") != "PublicServiceBlocked"
                or type(value.get("http_status")) is not int or value["http_status"] != http_status
                or value.get("finally_all_owned_resources_closed") != "PASS"
                or type(value.get("retained_root_cleanup_pending")) is not int
                or value["retained_root_cleanup_pending"] != 0
                or value.get("cleanup_errors", []) != []
                or value.get("reasons") == ["DIAGNOSTIC_INVALID"]):
            return invalid
        # Non-vacuous owned cleanup: the editor allocated one actual owner.
        cycles = value.get("cycles")
        if (not isinstance(cycles, list) or len(cycles) != 1
                or cycles[0].get("stage") != "behavior"
                or cycles[0].get("cleanup") != "PASS"
                or cycles[0].get("stages", {}).get("cleanup") != "PASS"
                or cycles[0].get("status") != "actualBlocked"):
            return invalid
        result["public_warning"] = {"reason": reason, "http_status": http_status}
    return result


def parse_managed_result(raw):
    def unique_pairs(pairs):
        selected = {}
        for key, value in pairs:
            if key in selected:
                raise ValueError("Duplicate structured field")
            selected[key] = value
        return selected
    if not isinstance(raw, str) or len(raw) > MAX_RESULT_BYTES or len(raw.encode("utf-8", "replace")) > MAX_RESULT_BYTES:
        return sanitize_managed_result(None)
    try:
        return sanitize_managed_result(json.loads(raw, object_pairs_hook=unique_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError())))
    except (ValueError, RecursionError):
        return sanitize_managed_result(None)


def cache_home():
    return Path("D:/.cache/oblp-tests") if os.name == "nt" else Path.home() / ".cache" / "oblp-tests"


def authorized():
    if os.environ.get("OBLP_MANAGED_INTEGRATION_ALLOW_WRITES") != "1":
        raise RuntimeError("OBLP_MANAGED_INTEGRATION_ALLOW_WRITES=1 is required")


def child_environment(directory, *, bridge_env=None):
    # Explicit allowlist: no app credentials, SUPERUSERS, editor/REST external
    # URLs, .env files, Java option injection, or per-plugin localstore maps.
    env = {key: value for key, value in os.environ.items() if key.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "JAVA_HOME", "GH_TOKEN",
        # Artifact downloads honour an environment proxy, so a worker must see the
        # same proxy selection the parent used. The upper-cased compare above makes
        # each entry cover both spellings.
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "OBLP_MANAGED_INTEGRATION_ALLOW_WRITES", "OBLP_REQUIRE_REAL_TESTS",
        "OBLP_MANAGED_TEST_CACHE", "OBLP_MANAGED_TEST_LIBS", "OBLP_MANAGED_TEST_JAVA",
        "OBLP_PUBLIC_RUN_ROOT", "OBLP_PUBLIC_RUN_TOKEN", "OBLP_PUBLIC_RUN_STATE",
    }}
    env.update(bridge_helper().forwarded_environment(os.environ) if bridge_env is None else bridge_env)
    token = uuid4().hex
    marker = directory / ".managed-test-owner"
    marker.write_text(token, encoding="ascii")
    env.update({"OBLP_MANAGED_WORKER_ROOT": str(directory.resolve()),
                "OBLP_MANAGED_WORKER_TOKEN": token,
                "HOME": str(directory), "USERPROFILE": str(directory),
                "TEMP": str(directory), "TMP": str(directory),
                "XDG_DATA_HOME": str(directory / "localstore-data"),
                "XDG_CONFIG_HOME": str(directory / "localstore-config"),
                "XDG_CACHE_HOME": str(directory / "localstore-cache"),
                "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
    return env


def bootstrap(directory):
    import nonebot
    from nonebot.adapters.onebot.v11 import Adapter

    nonebot.init(driver="~aiohttp", superusers=set(),
                 localstore_data_dir=directory / "localstore-data",
                 localstore_cache_dir=directory / "localstore-cache",
                 localstore_config_dir=directory / "localstore-config",
                 localstore_plugin_data_dir={}, localstore_plugin_cache_dir={},
                 localstore_plugin_config_dir={})
    nonebot.get_driver().register_adapter(Adapter)
    assert nonebot.load_plugin("nonebot_plugin_localstore") is not None
    import nonebot_plugin_localstore as store
    # Assert every path before importing the tested plugin (messages path is
    # computed at import). No real user messages file is read or written.
    for path in (store.BASE_DATA_DIR, store.BASE_CACHE_DIR, store.BASE_CONFIG_DIR):
        assert path.is_relative_to(directory)
    for mapping in (store.plugin_config.localstore_plugin_data_dir,
                    store.plugin_config.localstore_plugin_cache_dir,
                    store.plugin_config.localstore_plugin_config_dir):
        assert not mapping
    assert nonebot.load_plugin("nonebot_plugin_onebot_luckperms") is not None
    import nonebot_plugin_onebot_luckperms as root
    assert Path(root.PLUGIN_MESSAGE_FILE).is_relative_to(directory)
    assert not nonebot.get_driver().config.superusers
    assert not root._initialized and root._service is None and root.get_backend() is None
    return root


def warm_dependencies(data_root, report):
    value = os.environ.get("OBLP_MANAGED_TEST_LIBS")
    report["dependencies"] = "cold (official runtime may download libraries)"
    if not value:
        return
    from nonebot_plugin_onebot_luckperms.standalone.runtime import _reject_links
    source = Path(os.path.abspath(value))
    _reject_links(source)
    assert source.is_dir() and source.name == "libs", "warm source must be data/libs only"
    jars = list(source.iterdir())
    assert jars and all(p.is_file() and not p.is_symlink() and p.suffix == ".jar" for p in jars)
    target = data_root / "data" / "libs"
    target.mkdir(parents=True)
    for jar in jars:
        shutil.copyfile(jar, target / jar.name)
    # Managed runtime deliberately refuses unmarked nonempty data. This marker
    # describes our freshly created test root, NOT adoption of an existing DB.
    (data_root / ".managed-version").write_text("5.5.93", encoding="ascii")
    report["dependencies"] = "warm official libs copied; no DB/config/extensions adopted"
    report["warm_library_count"] = len(jars)


async def assert_closed(service, urls):
    from urllib.parse import urlsplit
    process = service._process
    assert service.state == "closed"
    if process is not None:
        assert not process.alive
        assert process.returncode is not None and process.state == "closed"
    assert service._lease is None or service._lease.file is None
    for url in urls:
        port = urlsplit(url).port
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1)
        except (ConnectionError, OSError):
            continue
        writer.close()
        await writer.wait_closed()
        raise AssertionError("Owned managed port still accepts connections after shutdown")


async def permission_cycle(client, service, report):
    import aiohttp
    from nonebot_plugin_onebot_luckperms.backend import ContextSet, PermissionNode, QueryOptions
    from tests.official.harness import EntityLedger

    ledger = EntityLedger()
    user = ledger.user()
    group = ledger.group()
    prefix = "oblp." + uuid4().hex
    context = ContextSet.from_dict({"group_id": uuid4().hex, "platform": "onebot_v11"})
    direct = PermissionNode(prefix + ".direct")
    contextual = PermissionNode(prefix + ".context", contexts=context)
    inherited = PermissionNode(prefix + ".inherited")
    sentinel = PermissionNode(prefix + ".sentinel")
    async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=10),
                                    headers={"Authorization": "Bearer " + service.rest_api_key}) as wire:
        async def expect(node, expected, options=None):
            options = options or QueryOptions()
            decision = await client.check(user, node.key, options)
            async with wire.post(service.rest_url + f"/user/{user}/permission-check",
                                 json={"permission": node.key, "queryOptions": options.to_payload()},
                                 allow_redirects=False) as response:
                assert response.status == 200
                oracle = await response.json()
            assert decision.result == oracle["result"] == expected
            assert decision.allowed is (expected == "true")
        try:
            assert "CLEAN_INSERT" in (await client.create_user(user, "ob" + uuid4().hex[:14]))["outcomes"]
            await client.create_group(group)
            await client.add_nodes("user", user, [direct, contextual, sentinel])
            await expect(direct, "true")
            stored = await client.get_nodes("user", user)
            exact = [n for n in stored if n.to_payload() == direct.to_payload()]
            assert len(exact) == 1
            await client.remove_nodes("user", user, exact)
            await expect(direct, "undefined")
            await expect(sentinel, "true")
            await expect(contextual, "true", QueryOptions(contexts=context))
            await expect(contextual, "undefined", QueryOptions(contexts=ContextSet.from_dict({"group_id": "wrong"})))
            await client.add_nodes("group", group, [inherited])
            parent = PermissionNode("group." + group)
            await client.add_nodes("user", user, [parent])
            await expect(inherited, "true")
            exact_parent = [n for n in await client.get_nodes("user", user) if n.to_payload() == parent.to_payload()]
            assert len(exact_parent) == 1
            await client.remove_nodes("user", user, exact_parent)
            await expect(inherited, "undefined")
            report["permission_set_revoke_context_inheritance_raw_readback"] = "PASS"
        finally:
            await ledger.cleanup(client)


async def manual_editor(client, bridge, report):
    import aiohttp
    from nonebot_plugin_onebot_luckperms.backend import ContextSet, PermissionNode, QueryOptions
    from nonebot_plugin_onebot_luckperms.editor.bridge import BridgeError, BridgeHTTPError
    from tests.official.harness import EntityLedger, PublicServiceBlocked

    ledger = EntityLedger()
    owner, target = ledger.user(), ledger.user()
    permission = "oblp." + uuid4().hex + ".editor"
    sentinel = permission + ".sentinel"
    ctx = ContextSet.from_dict({"platform": "onebot_v11", "bot_id": "900", "role": "member"})
    stage = "create_session_snapshot_upload"
    try:
        # Privilege is only for a random owner in this newly owned private DB.
        await client.add_nodes("user", owner, [PermissionNode("luckperms.*")])
        await client.add_nodes("user", target, [PermissionNode(sentinel)])
        session = await bridge.create_session(owner, "900", ctx, {"type": "user", "id": target},
                                             (permission,), realtime=False)
        assert session["realtime"] is False
        holder = session["snapshot"]["holders"][0]
        assert holder["type"] == "user" and holder["id"] == target
        proposal = {"sessionId": session["sessionId"], "changes": [{"type": "user", "id": target,
                    "nodes": holder["nodes"] + [{"key": permission, "value": True, "type": "permission"}]}]}
        stage = "proposal_upload"
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=45)) as wire:
            async with wire.post("https://usercontent.luckperms.net/post", allow_redirects=False,
                                 data=gzip.compress(json.dumps(proposal).encode()),
                                 headers={"Content-Type": "application/json", "Content-Encoding": "gzip"}) as response:
                http_status = response.status
                if type(http_status) is int and http_status in {429, 502, 503, 504}:
                    # Do not read any public failure payload or raise until both
                    # response and HTTP client have been released.
                    pass
                elif http_status not in {200, 201}:
                    raise RuntimeError("Official proposal upload unavailable")
                else:
                    code = (await response.json())["key"]
        if type(http_status) is int and http_status in {429, 502, 503, 504}:
            raise PublicServiceBlocked(http_status)
        stage = "apply"
        result = await bridge.apply(session["sessionId"], code, owner, "900", ctx)
        assert result["status"] == "applied", "partial/unknown/no_changes is not acceptance"
        assert (await client.check(target, permission, QueryOptions())).allowed
        assert (await client.check(target, sentinel, QueryOptions())).allowed
        stage = "replay"
        try:
            await bridge.apply(session["sessionId"], code, owner, "900", ctx)
        except BridgeHTTPError as error:
            assert error.status == 409
        else:
            raise AssertionError("Official manual apply replay was not rejected")
        report["manual_apply_readback_replay"] = "PASS"
        report["public_upload_budget"] = "one session snapshot + one proposal; no retries"
    except PublicServiceBlocked as error:
        # The canonical exact type is evidence only at our public proposal
        # boundary, never during session creation, apply, or unknown writes.
        if type(error) is PublicServiceBlocked and report.get("mode") == "editor" and stage == "proposal_upload":
            report.update(status="actualBlocked", blocked_stage=stage,
                          http_status=error.http_status, error_type="PublicServiceBlocked",
                          public_warning=error.evidence)
        else:
            report.update(status="FAIL", blocked_stage=stage, error_type=safe_error_type(error))
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, BridgeError) as error:
        # Only an actual transport/upstream failure is actualBlocked. A protocol
        # mismatch or 4xx authorization/conflict/replay failure remains FAIL.
        network_failure = (isinstance(error, (aiohttp.ClientError, asyncio.TimeoutError))
                           or type(error) is BridgeError
                           or isinstance(error, BridgeHTTPError) and error.status >= 500)
        if network_failure:
            report.update(status="actualBlocked", blocked_stage=stage, error_type=type(error).__name__)
        raise
    finally:
        await ledger.cleanup(client)


async def real_cycle(root, directory, mode, report, spawns):
    from nonebot_plugin_onebot_luckperms.config import OBLPConfig
    from nonebot_plugin_onebot_luckperms.standalone.process import check_java_version
    from nonebot_plugin_onebot_luckperms.editor.sessions import get_editor_manager

    report["stage"] = "provision"
    report["cycles"] = []
    java = os.environ.get("OBLP_MANAGED_TEST_JAVA", "java")
    report["java_major"] = await check_java_version(java)
    # Warm bytes must land where the plugin will look. localstore infers its
    # owning plugin from the call stack and raises outside a plugin context, so
    # ask the plugin itself rather than calling localstore from this script.
    cache_path, data_path = root.standalone_paths()
    data = Path(data_path)
    warm_dependencies(data, report)
    cache = Path(cache_path)
    if os.environ.get("OBLP_MANAGED_TEST_CACHE"):
        from nonebot_plugin_onebot_luckperms.standalone.cache import verify_cached_artifact
        from nonebot_plugin_onebot_luckperms.standalone.runtime import _reject_links
        from nonebot_plugin_onebot_luckperms.standalone.versions import resolve_version
        source_cache = Path(os.path.abspath(os.environ["OBLP_MANAGED_TEST_CACHE"]))
        _reject_links(source_cache)
        spec = resolve_version("5.5.93")
        cache.mkdir(parents=True, exist_ok=True)
        for pin in (spec.standalone, spec.rest):
            source_jar = source_cache / (pin.sha256 + ".jar")
            assert await verify_cached_artifact(source_jar, pin), "Supplied warm artifact cache is missing/invalid; no fallback download"
            shutil.copyfile(source_jar, cache / source_jar.name)
        report["artifact_cache"] = "two pinned SHA256 hits copied to private cache; runtime rehashes; shared source read-only"
    root.plugin_config = OBLPConfig(oblp_backend_mode="managed", oblp_standalone_version="5.5.93",
                                   oblp_java_command=java, oblp_standalone_startup_timeout=180,
                                   oblp_standalone_shutdown_timeout=3, oblp_editor_timeout=45)
    from nonebot_plugin_onebot_luckperms.standalone import runtime
    diagnostics = diagnostics_helper()
    services = []
    original_factory = root._create_startup_service
    current = None
    primary = None

    def capture_owner():
        nonlocal current
        service = original_factory()  # Real pure constructor; no production replacement.
        if service is not None:
            evidence = {}
            current = {"cycle": len(services) + 1, "stage": "provision", "status": "FAIL",
                       "stages": dict.fromkeys(STAGES, "NOT_RUN"), "cleanup": "UNCONFIRMED"}
            services.append((service, evidence, current))  # Capture BEFORE start/publication/class swap.
            report["cycles"].append(current)
            service.__class__ = diagnostics.observed_standalone_class(runtime, evidence)
        return service

    def stage(name):
        report["stage"] = name
        if current is not None:
            current["stage"] = name

    def passed(name):
        if current is not None:
            current["stages"][name] = "PASS"

    root._create_startup_service = capture_owner
    try:
        before = len(spawns)
        started = time.monotonic()
        # Download provisioning has no total deadline. The real owner's JVM
        # readiness and cleanup retain their independent bounded checks.
        await root._init()
        service = root._service
        passed("provision")
        stage("startup")
        assert root._initialized and root.get_backend() is not None
        # The editor bridge is one capability area: when it cannot be provisioned
        # the backend still starts, minus the editor. Record which branch this run
        # took so the report never implies the editor was verified when it was not.
        manager = get_editor_manager()
        urls = (service.rest_url, service.bridge_url)
        process = service._process
        report["startup_seconds"] = round(time.monotonic() - started, 3)
        report["owned_pid"] = process.pid
        assert process.alive and len(spawns) == before + 2  # property query and owned -jar
        assert (await root.get_backend().health())["healthy"] is True
        if manager is not None:
            health = await manager.bridge.health()
            assert health["healthy"] is True and health["luckPermsVersion"] == "5.5.93"
            assert health["profile"] == "lp-5.5.93"
            report["official_rest_bridge_profile"] = "PASS"
        else:
            assert service.bridge_degraded or service.bridge_fault is not None
            report["official_rest_bridge_profile"] = "NOT_VERIFIED"
            report["editor_bridge_absent_reason"] = (
                service.bridge_fault.category if service.bridge_fault is not None else "degraded")
        await root._init()
        await service.start()
        assert root._service is service and service._process is process and len(spawns) == before + 2
        report["repeated_start_no_extra_process"] = "PASS"
        passed("startup")
        stage("behavior")
        editor_unverified = False
        if mode == "editor":
            if manager is None:
                # Nothing to drive through the editor without a bridge. Skip the
                # editor behaviour but still shut down and clean up, so the run
                # proves the rest of the lifecycle instead of dying mid-way.
                editor_unverified = True
            else:
                await manual_editor(root.get_backend(), manager.bridge, report)
        else:
            await permission_cycle(root.get_backend(), service, report)
        if editor_unverified:
            current["stages"]["behavior"] = "NOT_VERIFIED"
        else:
            passed("behavior")
        stage("shutdown")
        await root._shutdown()
        await root._shutdown()
        assert root.get_backend() is None and get_editor_manager() is None
        assert root._service is None and not root._initialized
        await assert_closed(service, urls)
        report["shutdown_publication_clear_pid_reaped_ports_closed"] = "PASS"
        passed("shutdown")
        current["status"] = "PASS"
        if mode == "lifecycle":
            # Provisioning has no download deadline; readiness remains bounded.
            stage("restart")
            await root._init()
            restarted = root._service
            passed("provision")
            passed("startup")
            stage("restart")
            assert restarted is not service and restarted._process.pid != process.pid
            assert len(spawns) == before + 4
            restart_urls = (restarted.rest_url, restarted.bridge_url)
            passed("restart")
            stage("shutdown")
            await root._shutdown()
            await root._shutdown()
            await assert_closed(restarted, restart_urls)
            assert len(spawns) == before + 4
            report["second_owned_cycle_no_extra_process"] = "PASS"
            passed("shutdown")
            current["status"] = "PASS"
    except BaseException as error:
        primary = error
        if current is not None:
            evidence = services[-1][1]
            fallback = evidence.get("phase", report["stage"]) if report["stage"] in {"provision", "restart"} else report["stage"]
            failed_stage = safe_stage(evidence.get("failure_stage", fallback))
            stage(failed_stage if failed_stage in STAGES else report["stage"])
            if current["stage"] == "startup":
                passed("provision")
            current["stages"][current["stage"]] = "FAIL"
            current["status"] = report.get("status", "FAIL") if report.get("status") == "actualBlocked" else "FAIL"
        raise
    finally:
        # Preserve the primary error/cancel while attempting EVERY allocated owner,
        # even when root never publishes it. Cleanup evidence is independent.
        errors = []
        try:
            try:
                await root._shutdown()
            except BaseException as error:
                errors.append(safe_error_type(error))
            for service, evidence, cycle in services:
                try:
                    captured_urls = (service._rest_url, service._bridge_url)
                    await service.close()
                    await assert_closed(service, tuple(url for url in captured_urls if url))
                    cycle["cleanup"] = "NOT_STARTED" if service._process is None else "PASS"
                    cycle["stages"]["cleanup"] = "PASS"
                except BaseException as error:
                    errors.append(safe_error_type(error))
                    cycle["stages"]["cleanup"] = "FAIL"
                    cycle["cleanup"] = "UNCONFIRMED"
                errors.extend(safe_error_type(error) for error in evidence.get("cleanup_errors", [])[:32])
                try:
                    cycle["diagnostic"] = diagnostics.snapshot(evidence)
                except BaseException as error:
                    errors.append(safe_error_type(error))
                    cycle["diagnostic"] = {"failure_class": safe_error_type(error), "coverage": "NO_PROCESS_OBSERVED"}
                    report["reasons"] = ["DIAGNOSTIC_INVALID"]
            retained = {task for task in root._cleanup_tasks if not task.done()}
            if retained:
                _, pending = await asyncio.wait(retained, timeout=10)
                if pending:
                    errors.append("retained_root_cleanup_not_settled")
            if any(task.done() and (task.cancelled() or task.exception() is not None) for task in root._cleanup_tasks):
                errors.append("retained_root_cleanup_failed")
            report["retained_root_cleanup_pending"] = sum(not task.done() for task in root._cleanup_tasks)
            try:
                assert root.get_backend() is None and get_editor_manager() is None and root._service is None
            except BaseException as error:
                errors.append(safe_error_type(error))
            report["managed_jvm_launches"] = sum("-jar" in argv for argv in spawns)
            report["finally_all_owned_resources_closed"] = "UNCONFIRMED" if errors else "PASS" if services else "NOT_RUN"
            if errors:
                report["cleanup_errors"] = errors
                if primary is None:
                    stage("cleanup")
                    raise RuntimeError("Owned managed resource cleanup failed")
        finally:
            root._create_startup_service = original_factory


async def unknown_version(root, directory, report, spawns):
    from nonebot_plugin_onebot_luckperms.config import OBLPConfig
    from nonebot_plugin_onebot_luckperms.standalone.runtime import ManagedStandalone

    service = ManagedStandalone(OBLPConfig(oblp_standalone_version="unknown-integration-release"),
                                data_dir=directory / "unknown-data", cache_dir=directory / "unknown-cache")
    # Audit rejects actual IO boundaries instead of substituting a fake server.
    audit_active = True
    def deny(event, arguments):
        if audit_active and event in {"subprocess.Popen", "socket.connect", "socket.bind"}:
            raise AssertionError("Unknown version attempted process/network IO")
    sys.addaudithook(deny)
    try:
        try:
            await service.start()
        except ValueError as error:
            assert "Unsupported LuckPerms version" in str(error)
        else:
            raise AssertionError("Unknown version was accepted")
        assert not spawns and service._process is None
        assert not service.data_dir.exists() and not service.cache_dir.exists()
        report["unknown_version_before_download_java_directory_io"] = "PASS"
    finally:
        try:
            await service.close()
        finally:
            audit_active = False  # Python audit hooks cannot be unregistered.


def worker(mode):
    authorized()
    directory = Path.cwd().resolve()
    expected = os.environ.get("OBLP_MANAGED_WORKER_ROOT")
    assert expected and directory == Path(expected).resolve(), "worker cwd must equal its explicit parent-owned private root"
    assert directory.name.startswith("managed-"), "worker root must be a freshly allocated managed test directory"
    assert all(not p.is_symlink() and not getattr(p, "is_junction", lambda: False)()
               for p in (directory, *directory.parents)), "worker root must not traverse links"
    marker = directory / ".managed-test-owner"
    assert not marker.is_symlink(), "worker marker must not be a link"
    token = os.environ.get("OBLP_MANAGED_WORKER_TOKEN", "")
    assert len(token) == 32 and all(c in "0123456789abcdef" for c in token)
    assert marker.is_file() and marker.stat().st_size == 32 and marker.read_text("ascii") == token, "worker requires exact private parent marker"
    root = bootstrap(directory)
    report = {"mode": mode, "status": "PASS", "stage": "provision"}
    spawns = []
    audit_active = True
    audit_failed = False
    def audit(event, arguments):
        nonlocal audit_failed
        if not audit_active or event != "subprocess.Popen":
            return
        try:
            argv = arguments[1]
            if isinstance(argv, str):
                # Windows exposes command-line text, not a POSIX argv. Malformed
                # observation must never prevent another program from starting.
                import shlex
                argv = shlex.split(argv, posix=False)
            spawns.append(tuple(str(part) for part in argv))
        except Exception:
            audit_failed = True  # Payload-free failure evidence, not acceptance.
    sys.addaudithook(audit)
    try:
        # Do not wrap provisioning/runtime in a total deadline. Real readiness,
        # requests and owned cleanup remain bounded; CI job limits are external.
        # Unknown mode must not inspect bridge metadata or install any override.
        activation = nullcontext() if mode == "unknown" else bridge_helper().activate("5.5.93")
        with activation:
            coroutine = unknown_version(root, directory, report, spawns) if mode == "unknown" else real_cycle(root, directory, mode, report, spawns)
            asyncio.run(coroutine)
    except BaseException as error:
        if report["status"] != "actualBlocked":
            report["status"] = "FAIL"
        report["error_type"] = safe_error_type(error)
        # Never dump exceptions/tracebacks containing HTTP payloads or credentials.
        if os.environ.get("OBLP_MANAGED_TEST_DEBUG") == "1":
            import traceback
            traceback.print_exc()
    finally:
        audit_active = False  # A direct fixture call must not leak into later tests.
    if audit_failed:
        report.update(status="FAIL", error_type="ObserverError")
    report = sanitize_managed_result(report)
    print(RESULT_PREFIX + json.dumps(report, ensure_ascii=True))
    return 0 if report["status"] == "PASS" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridge-build", type=Path, help="Explicit test-only checked source build receipt (not production Release metadata)")
    parser.add_argument("--worker", choices=("unknown", "lifecycle", "editor"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        if args.bridge_build:
            raise ValueError("Worker only accepts parent-attested bridge transfer")
        return worker(args.worker)
    authorized()
    bridge_env = bridge_helper().environment(args.bridge_build) if args.bridge_build else {}
    home = cache_home()
    home.mkdir(parents=True, exist_ok=True)
    # A new Python/pytest process cannot inherit stale root lifecycle locks or
    # monkeypatches from unit fixtures. Do not load repository conftest here.
    with tempfile.TemporaryDirectory(prefix="managed-pytest-", dir=home) as name:
        directory = Path(name).resolve()
        env = child_environment(directory, bridge_env=bridge_env)
        command = [sys.executable, "-m", "pytest", "--noconftest", "-p", "no:cacheprovider",
                   "--rootdir", str(directory), str(ROOT / "tests/test_managed_official_integration.py"), "-q", "-s"]
        return subprocess.run(command, cwd=directory, env=env).returncode


if __name__ == "__main__":
    raise SystemExit(main())
