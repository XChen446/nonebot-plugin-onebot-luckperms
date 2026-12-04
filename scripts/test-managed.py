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
import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
RESULT_PREFIX = "OBLP_MANAGED_RESULT="


def cache_home():
    return Path("D:/.cache/oblp-tests") if os.name == "nt" else Path.home() / ".cache" / "oblp-tests"


def authorized():
    if os.environ.get("OBLP_MANAGED_INTEGRATION_ALLOW_WRITES") != "1":
        raise RuntimeError("OBLP_MANAGED_INTEGRATION_ALLOW_WRITES=1 is required")


def child_environment(directory):
    # Explicit allowlist: no app credentials, SUPERUSERS, editor/REST external
    # URLs, .env files, Java option injection, or per-plugin localstore maps.
    env = {key: value for key, value in os.environ.items() if key.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "JAVA_HOME",
        "OBLP_MANAGED_INTEGRATION_ALLOW_WRITES", "OBLP_REQUIRE_REAL_TESTS",
        "OBLP_MANAGED_TEST_CACHE", "OBLP_MANAGED_TEST_LIBS", "OBLP_MANAGED_TEST_JAVA",
        "OBLP_PUBLIC_RUN_ROOT", "OBLP_PUBLIC_RUN_TOKEN", "OBLP_PUBLIC_RUN_STATE",
    }}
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
    assert service.state == "closed" and not process.alive
    assert process.returncode is not None and process.state == "closed"
    assert service._lease.file is None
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
    from tests.official.harness import EntityLedger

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
                if response.status not in {200, 201}:
                    report.update(status="actualBlocked", blocked_stage=stage, http_status=response.status)
                    raise RuntimeError("Official proposal upload unavailable")
                code = (await response.json())["key"]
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

    java = os.environ.get("OBLP_MANAGED_TEST_JAVA", "java")
    report["java_major"] = await check_java_version(java)
    data = directory / "managed"
    warm_dependencies(data, report)
    cache = directory / "artifacts"
    if os.environ.get("OBLP_MANAGED_TEST_CACHE"):
        from nonebot_plugin_onebot_luckperms.standalone.cache import verify_cached_artifact
        from nonebot_plugin_onebot_luckperms.standalone.runtime import _reject_links
        from nonebot_plugin_onebot_luckperms.standalone.versions import resolve_version
        source_cache = Path(os.path.abspath(os.environ["OBLP_MANAGED_TEST_CACHE"]))
        _reject_links(source_cache)
        spec = resolve_version("5.5.93")
        cache.mkdir()
        for pin in (spec.standalone, spec.rest):
            source_jar = source_cache / (pin.sha256 + ".jar")
            assert await verify_cached_artifact(source_jar, pin), "Supplied warm artifact cache is missing/invalid; no fallback download"
            shutil.copyfile(source_jar, cache / source_jar.name)
        report["artifact_cache"] = "two pinned SHA256 hits copied to private cache; runtime rehashes; shared source read-only"
    root.plugin_config = OBLPConfig(oblp_backend_mode="managed", oblp_standalone_version="5.5.93",
                                   oblp_standalone_cache_dir=str(cache), oblp_standalone_data_dir=str(data),
                                   oblp_java_command=java, oblp_standalone_startup_timeout=180,
                                   oblp_standalone_shutdown_timeout=3, oblp_editor_timeout=45)
    services = []
    try:
        before = len(spawns)
        started = time.monotonic()
        # Provisioning has two 120s download budgets before the independent
        # 180s JVM readiness budget. Cleanup is awaited separately, not killed.
        await asyncio.wait_for(root._init(), 450)
        service = root._service
        services.append(service)
        assert root._initialized and root.get_backend() is not None
        manager = get_editor_manager()
        assert manager is not None
        urls = (service.rest_url, service.bridge_url)
        process = service._process
        report["startup_seconds"] = round(time.monotonic() - started, 3)
        report["owned_pid"] = process.pid
        assert process.alive and len(spawns) == before + 2  # -version and -jar
        assert (await root.get_backend().health())["healthy"] is True
        health = await manager.bridge.health()
        assert health["healthy"] is True and health["luckPermsVersion"] == "5.5.93"
        assert health["profile"] == "lp-5.5.93"
        report["official_rest_bridge_profile"] = "PASS"
        await root._init()
        await service.start()
        assert root._service is service and service._process is process and len(spawns) == before + 2
        report["repeated_start_no_extra_process"] = "PASS"
        if mode == "editor":
            await manual_editor(root.get_backend(), manager.bridge, report)
        else:
            await permission_cycle(root.get_backend(), service, report)
        await root._shutdown()
        await root._shutdown()
        assert root.get_backend() is None and get_editor_manager() is None
        assert root._service is None and not root._initialized
        await assert_closed(service, urls)
        report["shutdown_publication_clear_pid_reaped_ports_closed"] = "PASS"
        if mode == "lifecycle":
            # Provisioning and readiness have independent budgets.
            await asyncio.wait_for(root._init(), 450)
            restarted = root._service
            services.append(restarted)
            assert restarted is not service and restarted._process.pid != process.pid
            assert len(spawns) == before + 4
            restart_urls = (restarted.rest_url, restarted.bridge_url)
            await root._shutdown()
            await root._shutdown()
            await assert_closed(restarted, restart_urls)
            assert len(spawns) == before + 4
            report["second_owned_cycle_no_extra_process"] = "PASS"
        report["managed_jvm_launches"] = sum("-jar" in argv for argv in spawns)
    finally:
        # Shutdown root even when init fails; then independently close every
        # captured owner. A failing closer must not bypass the other closers.
        errors = []
        try:
            await root._shutdown()
        except BaseException as error:
            errors.append(type(error).__name__)
        for service in services:
            try:
                captured_urls = (service._rest_url, service._bridge_url)
                await service.close()
                assert not service._process.alive and service._process.returncode is not None
                if all(captured_urls):
                    await assert_closed(service, captured_urls)
            except BaseException as error:
                errors.append(type(error).__name__)
        retained = {task for task in root._cleanup_tasks if not task.done()}
        if retained:
            _, pending = await asyncio.wait(retained, timeout=10)
            if pending:
                errors.append("retained_root_cleanup_not_settled")
        failed_cleanup = [task for task in root._cleanup_tasks
                          if task.done() and (task.cancelled() or task.exception() is not None)]
        if failed_cleanup:
            errors.append("retained_root_cleanup_failed")
        report["retained_root_cleanup_pending"] = sum(not task.done() for task in root._cleanup_tasks)
        if not errors:
            assert root.get_backend() is None and get_editor_manager() is None and root._service is None
            report["finally_all_owned_resources_closed"] = ("PASS" if services else
                "NOT_VERIFIED: startup failed before owner publication; root cleanup settled only")
        if errors:
            report["cleanup_errors"] = errors
            raise RuntimeError("Owned managed resource cleanup failed")


async def unknown_version(root, directory, report, spawns):
    from nonebot_plugin_onebot_luckperms.config import OBLPConfig
    from nonebot_plugin_onebot_luckperms.standalone.runtime import ManagedStandalone

    service = ManagedStandalone(OBLPConfig(oblp_standalone_version="unknown-integration-release"),
                                data_dir=directory / "unknown-data", cache_dir=directory / "unknown-cache")
    # Audit rejects actual IO boundaries instead of substituting a fake server.
    def deny(event, arguments):
        if event in {"subprocess.Popen", "socket.connect", "socket.bind"}:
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
        await service.close()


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
    report = {"mode": mode, "status": "PASS", "isolated_root": str(directory)}
    spawns = []
    def audit(event, arguments):
        if event == "subprocess.Popen":
            argv = arguments[1]
            if isinstance(argv, str):
                # Windows audit exposes a quoted command-line string, POSIX a
                # sequence. Iterating a Windows string would count characters.
                import shlex
                argv = shlex.split(argv, posix=False)
            spawns.append(tuple(str(part) for part in argv))
    sys.addaudithook(audit)
    try:
        coroutine = unknown_version(root, directory, report, spawns) if mode == "unknown" else real_cycle(root, directory, mode, report, spawns)
        # Cooperative deadline: permits both provisioning/start cycles and
        # always awaits owned cleanup. Not an unsafe hard kill of parent Python.
        asyncio.run(asyncio.wait_for(coroutine, 1000))
    except BaseException as error:
        if report["status"] != "actualBlocked":
            report["status"] = "FAIL"
        report["error_type"] = type(error).__name__
        # Never dump exceptions/tracebacks containing HTTP payloads or credentials.
    print(RESULT_PREFIX + json.dumps(report, ensure_ascii=True))
    return 0 if report["status"] == "PASS" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=("unknown", "lifecycle", "editor"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        return worker(args.worker)
    authorized()
    home = cache_home()
    home.mkdir(parents=True, exist_ok=True)
    # A new Python/pytest process cannot inherit stale root lifecycle locks or
    # monkeypatches from unit fixtures. Do not load repository conftest here.
    with tempfile.TemporaryDirectory(prefix="managed-pytest-", dir=home) as name:
        directory = Path(name).resolve()
        env = child_environment(directory)
        command = [sys.executable, "-m", "pytest", "--noconftest", "-p", "no:cacheprovider",
                   "--rootdir", str(directory), str(ROOT / "tests/test_managed_official_integration.py"), "-q", "-s"]
        return subprocess.run(command, cwd=directory, env=env).returncode


if __name__ == "__main__":
    raise SystemExit(main())
