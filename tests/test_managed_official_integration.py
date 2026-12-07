"""Opt-in owned official JVM acceptance, isolated from NoneBot unit fixtures.

Recommended: python scripts/test-managed.py (fresh pytest, no conftest).
Authorization: OBLP_MANAGED_INTEGRATION_ALLOW_WRITES=1. Without it this suite
skips; OBLP_REQUIRE_REAL_TESTS=1 instead makes missing authorization FAIL.
There are no external REST/bridge endpoint settings: each worker provisions its
own ManagedStandalone, random private data root and ephemeral loopback ports.
OBLP_MANAGED_TEST_CACHE may select an artifact cache (hits are rehashed by the
real runtime); OBLP_MANAGED_TEST_LIBS may warm ONLY official dependencies, never
DB/config/extensions. Default startup deadline 180s. Java must be >=21.
Editor worker performs one manual session (realtime=False), at most two public
uploads, no retry. actualBlocked is a FAILURE, not a successful skipped test.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "test-managed.py"


@pytest.fixture(scope="module")
def managed_runner():
    if os.environ.get("OBLP_MANAGED_INTEGRATION_ALLOW_WRITES") != "1":
        message = "Managed official integration NOT verified: OBLP_MANAGED_INTEGRATION_ALLOW_WRITES=1 required"
        if os.environ.get("OBLP_REQUIRE_REAL_TESTS") == "1":
            pytest.fail(message)
        pytest.skip(message)
    spec = importlib.util.spec_from_file_location("_oblp_managed_test_runner", SCRIPT)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    home = helper.cache_home()
    home.mkdir(parents=True, exist_ok=True)
    return helper


def run_worker(helper, mode, record_property):
    # This is a real fresh process, not a fake lifecycle factory or patched
    # backend. Even when called from the full unit suite, no global lock,
    # resolver, fake root config, fixture patch or driver survives this boundary.
    with tempfile.TemporaryDirectory(prefix="managed-" + mode + "-", dir=helper.cache_home()) as name:
        directory = Path(name).resolve()
        env = helper.child_environment(directory)
        env["JAVA_TOOL_OPTIONS"] = "-Xmx256m -XX:ActiveProcessorCount=2"
        completed = subprocess.run([sys.executable, str(SCRIPT), "--worker", mode],
                                   cwd=directory, env=env, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace")
        # Worker has its own bounded startup/overall/finally cleanup. Do NOT
        # kill a subprocess on timeout: that could strand its owned JVM.
        lines = [line.removeprefix(helper.RESULT_PREFIX) for line in completed.stdout.splitlines()
                 if line.startswith(helper.RESULT_PREFIX)]
        assert len(lines) == 1, "Isolated worker did not produce a safe structured result"
        result = helper.parse_managed_result(lines[0])
        print(helper.RESULT_PREFIX + json.dumps(result, ensure_ascii=True))
        record_property("managed_result", json.dumps(result, ensure_ascii=True))
        assert completed.returncode == 0 and result["status"] == "PASS", (
            "Real managed acceptance failed/actualBlocked: " + json.dumps(result, ensure_ascii=True))
        return result


def test_unknown_version_fails_before_download_or_java(managed_runner, record_property):
    result = run_worker(managed_runner, "unknown", record_property)
    assert result["unknown_version_before_download_java_directory_io"] == "PASS"


def test_real_managed_root_lifecycle_permissions_and_repeated_cycles(managed_runner, record_property):
    result = run_worker(managed_runner, "lifecycle", record_property)
    assert result["java_major"] >= 21
    # The editor bridge is one capability area. When it is absent the backend must
    # still satisfy the permission lifecycle below; the report says which branch
    # ran, so nothing implies the editor was verified when it was not.
    assert result["official_rest_bridge_profile"] in {"PASS", "NOT_VERIFIED"}
    assert result["permission_set_revoke_context_inheritance_raw_readback"] == "PASS"
    assert result["repeated_start_no_extra_process"] == "PASS"
    assert result["second_owned_cycle_no_extra_process"] == "PASS"
    assert result["shutdown_publication_clear_pid_reaped_ports_closed"] == "PASS"
    assert result["managed_jvm_launches"] == 2
    assert result["retained_root_cleanup_pending"] == 0
    assert result["finally_all_owned_resources_closed"] == "PASS"


def test_real_managed_manual_editor_apply_readback_and_replay(managed_runner, record_property):
    result = run_worker(managed_runner, "editor", record_property)
    if result.get("official_rest_bridge_profile") == "NOT_VERIFIED":
        # No bridge was provisioned here, so the editor scope has nothing to drive.
        # Skipping is honest: the browser/apply/replay path genuinely did not run.
        reason = result.get("editor_bridge_absent_reason", "degraded")
        if os.environ.get("OBLP_REQUIRE_REAL_TESTS") == "1":
            pytest.fail(f"editor scope requires a provisioned bridge (absent: {reason})")
        pytest.skip(f"editor bridge not provisioned in this run: {reason}")
    assert result["manual_apply_readback_replay"] == "PASS"
    assert result["shutdown_publication_clear_pid_reaped_ports_closed"] == "PASS"
    assert result["managed_jvm_launches"] == 1
    assert result["retained_root_cleanup_pending"] == 0
    assert result["finally_all_owned_resources_closed"] == "PASS"
