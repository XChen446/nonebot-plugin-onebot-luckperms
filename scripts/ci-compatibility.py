"""Pinned compatibility acceptance (no deployment, dispatch or public editor).

Preparation creates, copies and removes stopped official linux/amd64 containers;
no image is started and no Jar preload command is executed. Docker daemon and
pwsh/JDK must already be installed (ubuntu-24.04 hosted runners include pwsh).
Build tests use fresh source classes. Managed acceptance passes an attested local
Jar to the production loader; missing bytes use its Release download and must
match the same receipt. No missing build/source proof is invented. Different compiler bytecode is allowed; class
cap is Java 21. Runtime owns one private JVM and always awaits its cleanup.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack
import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4
import zipfile

import java_utilities

ROOT = Path(__file__).resolve().parents[1]
RESULT_PREFIX = "OBLP_COMPATIBILITY_RESULT="
MAX_JAR = 64 * 1024 * 1024


def versions_module():
    # Offline pins can be consulted before NoneBot init or any network/directory IO.
    name = "_oblp_ci_versions"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "nonebot_plugin_onebot_luckperms/standalone/versions.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def digest(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_JAR:
        raise ValueError("Invalid bounded regular Jar")
    with path.open("rb") as stream:
        sha = hashlib.sha256()
        while chunk := stream.read(65536):
            sha.update(chunk)
        return sha.hexdigest()


def verify_pin(path, pin):
    if path.stat().st_size != pin.size or digest(path) != pin.sha256:
        raise ValueError("Official Jar does not match version pin")


def safe_print(text):
    """Diagnostic output must never mask an actual leaf result on legacy consoles."""
    try:
        print(text)
    except UnicodeError:
        encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
        escaped = str(text).encode(encoding, errors='backslashreplace').decode(encoding)
        sys.stdout.write(escaped + '\n')


def log_text(path):
    # Native javac can emit local-codepage stderr even beside UTF-8 pwsh output.
    # Retain raw bytes on disk; replacement is only for diagnostic display/markers.
    try:
        return Path(path).read_text('utf-8-sig', errors='replace')
    except OSError as error:
        return '[log unavailable: ' + type(error).__name__ + ']'


def build_environment():
    return dict({k: v for k, v in os.environ.items() if k.upper() != 'GH_TOKEN'},
                JAVA_TOOL_OPTIONS='-Xmx256m -XX:ActiveProcessorCount=2',
                PYTHONIOENCODING='utf-8')


def cli(argv, *, cwd=None, env=None, timeout=180, log=None):
    # Leaf inspections/cleanup may be bounded; downloads (Docker pull), Python
    # managed owners and pwsh builds never receive an outer total deadline.
    # CI platform job limits still apply and may interrupt unfinished downloads.
    if log:
        with log.open("w", encoding="utf-8") as stream:
            result = subprocess.run(argv, cwd=cwd, env=env, stdout=stream,
                                    stderr=subprocess.STDOUT, timeout=timeout)
    else:
        result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode:
        raise RuntimeError("CLI failed: " + Path(str(argv[0])).name + " exit=" + str(result.returncode))
    return (getattr(result, "stdout", None) or "") + (getattr(result, "stderr", None) or "")


def java_toolchain(executor=cli, env=None):
    version = java_utilities.lookup_property(
        "java.runtime.version", java_executable="java", use_env=False)
    if (not isinstance(version, str) or len(version) > 128 or not version.isascii()
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*(?:-[A-Za-z0-9.]+)?(?:\+[0-9]+)?(?:-[A-Za-z0-9.-]+)?", version.strip())):
        raise ValueError("Invalid Java runtime version property")
    return {"java": version.strip(),
            "javac": executor(["javac", "-version"], env=env, timeout=10).strip()}


def image_reference(pin):
    return f"{pin.registry}/{pin.repository}@{pin.index_digest}"


def copy_official(pin, jar, libs, executor=cli):
    image = image_reference(pin)
    # Prefer an already downloaded exact immutable index; never trust a tag.
    try:
        info = json.loads(executor(["docker", "image", "inspect", image]))[0]
    except RuntimeError:
        executor(["docker", "pull", "--platform", "linux/amd64", image], timeout=None)
        info = json.loads(executor(["docker", "image", "inspect", image]))[0]
    if image not in info.get("RepoDigests", []):
        raise ValueError("Docker cache does not attest requested immutable index")
    if info.get("Architecture") != "amd64" or info.get("Os") != "linux":
        raise ValueError("Pinned image is not linux/amd64")
    name = "oblp-ci-copy-" + uuid4().hex
    try:
        executor(["docker", "create", "--platform", "linux/amd64", "--name", name, image])
        executor(["docker", "cp", name + ":/" + pin.member, str(jar)])
        if libs is not None:
            executor(["docker", "cp", name + ":/opt/luckperms/data/libs/.", str(libs)])
    finally:
        # A known unique name also covers a timed-out create whose ID was lost.
        executor(["docker", "rm", "-f", name])
    verify_pin(jar, pin)
    return {"index": pin.index_digest, "amd64_manifest": pin.manifest_digest,
            "expected_copy_layer": pin.layer_digest, "platform": "linux/amd64",
            "observed_repo_digests": info["RepoDigests"], "observed_image_id": info.get("Id"),
            "verification": "Docker immutable index + platform; actual Jar pin hash; layer bytes not independently rehashed"}


def extract_internal(outer, target):
    with zipfile.ZipFile(outer) as archive:
        entries = [e for e in archive.infolist() if e.filename == "luckperms-standalone.jarinjar"]
        if len(entries) != 1 or not 0 < entries[0].file_size <= MAX_JAR:
            raise ValueError("Invalid official embedded internal Jar")
        raw = archive.read(entries[0])
    target.write_bytes(raw)
    if digest(target) != hashlib.sha256(raw).hexdigest():
        raise ValueError("Embedded internal Jar changed")
    return digest(target)


def library_hashes(libs):
    jars = sorted(libs.iterdir())
    if not jars or any(p.suffix != ".jar" for p in jars):
        raise ValueError("Official libs must contain only Jars")
    hashes = {p.name: digest(p) for p in jars}
    for name in ("okhttp-3.14.9-remapped.jar", "okio-1.17.6-remapped.jar"):
        if name not in hashes:
            raise ValueError("Official compile dependency missing")
    return hashes


def prepare(version, cache, executor=cli):
    spec = versions_module().resolve_version(version)
    # All extraction goes to a new staging directory. Never adopt a local DB.
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ci-prepare-", dir=cache) as directory:
        stage = Path(directory)
        libs = stage / "libs"
        libs.mkdir()
        outer, rest = stage / "luckperms-standalone.jar", stage / "luckperms-rest-api-v1.jar"
        provenance = {"standalone": copy_official(spec.standalone, outer, libs, executor)}
        # REST Jar comes from its own old image; new engine uses its own libs.
        provenance["rest"] = copy_official(spec.rest, rest, None, executor)
        internal_hash = extract_internal(outer, stage / "luckperms-internal.jar")
        hashes = library_hashes(libs)
        target = cache / ("lp-" + version)
        target.mkdir(exist_ok=True)
        for name in (outer.name, rest.name, "luckperms-internal.jar"):
            shutil.copyfile(stage / name, target / name)
        if (target / "libs").exists():
            shutil.rmtree(target / "libs")
        shutil.copytree(libs, target / "libs")
        artifacts = target / "artifacts"
        artifacts.mkdir(exist_ok=True)
        for pin, jar in ((spec.standalone, outer), (spec.rest, rest)):
            shutil.copyfile(jar, artifacts / (pin.sha256 + ".jar"))
        evidence = {"version": version, "provenance": provenance, "outer_sha256": spec.standalone.sha256,
                    "rest_sha256": spec.rest.sha256, "embedded_internal_sha256": internal_hash,
                    "official_libraries": hashes, "preparation": "stopped Docker create/cp; no image/Jar executed"}
        (target / "preparation.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        return target, evidence


def bridge_summary(raw):
    import io
    with zipfile.ZipFile(io.BytesIO(raw)) as jar:
        names = sorted(e.filename for e in jar.infolist() if not e.is_dir() and e.filename != "META-INF/MANIFEST.MF")
        classes = [jar.read(n) for n in names if n.endswith(".class")]
        if not classes or any(c[:4] != b"\xca\xfe\xba\xbe" or int.from_bytes(c[6:8], "big") > 65 for c in classes):
            raise ValueError("Bridge class exceeds Java 21 cap")
        return {"sha256": hashlib.sha256(raw).hexdigest(), "entries": names,
                "max_class_major": max(int.from_bytes(c[6:8], "big") for c in classes)}


def build(version, cache, output, executor=cli):
    source_sha = test_bridge_helper().source_sha256()
    env = build_environment()
    toolchain = java_toolchain(executor=executor, env=env)
    artifacts = ROOT / f'java-editor-bridge/target/lp-{version}'
    # Never collect an old suite report if the real build fails before reaching mains.
    for name in ('java-suites.json', 'test-results.txt', 'official-abi-refs.txt', 'production-javap.txt'):
        (artifacts / name).unlink(missing_ok=True)
    try:
        executor(["pwsh", "-NoProfile", "-File", str(ROOT / "java-editor-bridge/build.ps1"),
                  "-LpVersion", version, "-LpCache", str(cache), "-OfficialLibs", str(cache / "libs")],
                 cwd=ROOT, env=env, timeout=None, log=output / "build.log")
    finally:
        for name in ('java-suites.json', 'test-results.txt', 'official-abi-refs.txt', 'production-javap.txt'):
            if (artifacts / name).is_file():
                shutil.copyfile(artifacts / name, output / name)
        if (output / 'build.log').exists():
            safe_print(log_text(output / 'build.log'))
    artifact = artifacts / f'editor-bridge-1.0.0-lp-{version}.jar'
    if test_bridge_helper().source_sha256() != source_sha:
        raise ValueError("Bridge source changed during compilation")
    evidence = bridge_summary(artifact.read_bytes())
    evidence["source_sha256"] = source_sha
    evidence["toolchain"] = toolchain
    shutil.copyfile(artifact, output / artifact.name)
    for name in ("test-results.txt", "official-abi-refs.txt", "production-javap.txt", "java-suites.json"):
        shutil.copyfile(artifact.parent / name, output / name)
    record_bridge_build(output / artifact.name, source_sha, evidence["sha256"])
    return evidence


def record_bridge_build(bridge, source_sha, bridge_sha):
    bridge.with_suffix(".source.json").write_text(json.dumps({"source_sha256": source_sha, "bridge_sha256": bridge_sha, "bridge_size": bridge.stat().st_size}), encoding="utf-8")


def managed_helper():
    spec = importlib.util.spec_from_file_location("_ci_managed_bootstrap", ROOT / "scripts/test-managed.py")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


def test_bridge_helper():
    return candidate_helper().source_module("_oblp_ci_test_bridge", "test-only-bridge.py")


def startup_diagnostics_helper():
    name = "_oblp_ci_startup_diagnostics"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts/startup-diagnostics.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


async def close_all(resources):
    errors = []
    for resource in resources:
        if resource is not None:
            try:
                await resource.close()
            except BaseException as error:
                errors.append(type(error).__name__)
    return errors


async def runtime_case(version, cache, directory, report, fresh_bridge=None, candidate=None):
    if not candidate:
        versions_module().resolve_version(version)  # reject before assets/bootstrap IO
    helper = managed_helper()
    helper.bootstrap(directory)
    from nonebot_plugin_onebot_luckperms.config import OBLPConfig
    from nonebot_plugin_onebot_luckperms.standalone.runtime import ManagedStandalone, _PENDING_CLEANUP
    from nonebot_plugin_onebot_luckperms.standalone.loader import LocalBridge
    import nonebot_plugin_onebot_luckperms.standalone.runtime as runtime_module
    from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient, PermissionNode, ContextSet, QueryOptions
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
    original_runtime_resolver = runtime_module.resolve_version
    original_runtime_loader = runtime_module.ensure_bridge_resource
    # Missing local bytes keep the real parent expectation, never fabricate proof.
    local = None
    if candidate:
        candidate_module = candidate_helper()
        candidate_module.validate_worker_candidate(candidate)
        candidate_spec = candidate_module.read_candidate(candidate, cache, live=True)
        attestation = json.loads(Path(candidate).read_text("utf-8"))
        if candidate_spec.version != version:
            raise ValueError("Candidate version does not match parent attestation")
    else:
        attestation = {"bridge_sha256": os.environ.get("OBLP_CI_FRESH_BRIDGE_SHA256"),
                       "bridge_size": int(os.environ.get("OBLP_CI_FRESH_BRIDGE_SIZE", "0")),
                       "source_sha256": os.environ.get("OBLP_CI_SOURCE_SHA256")}
    if fresh_bridge:
        sha, size = attestation.get("bridge_sha256"), attestation.get("bridge_size")
        if (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha)
                or type(size) is not int or not 0 < size <= 8 * 1024 * 1024
                or attestation.get("source_sha256") != test_bridge_helper().source_sha256()):
            raise ValueError("Fresh Jar/source is missing valid parent build attestation")
        fresh_bridge = test_bridge_helper().reject_links(fresh_bridge)
        local = LocalBridge(fresh_bridge, sha, size)
        report["expected_bridge_sha256"] = sha  # expectation, not observed bytes
        if fresh_bridge.exists():
            raw = test_bridge_helper().bounded_bytes(fresh_bridge, 8 * 1024 * 1024)
            if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
                raise ValueError("Fresh Jar does not match parent build attestation")
            test_bridge_helper().validate_jar(raw)
            report["tested_bridge"] = bridge_summary(raw)
    elif candidate:
        raise ValueError("Candidate requires an explicit parent-attested bridge path")
    approved_local = local
    bridge_loader = original_runtime_loader
    async def ensure_bridge_resource(selected, cache_dir, *, local=None):
        if selected != version or local is not None and local != approved_local:
            raise ValueError("CI bridge requires exact attested version and receipt")
        # The candidate context is the sole authority for its live resolver and
        # parent-attested bridge. This callback only records observed bytes.
        resource = (await bridge_loader(selected, cache_dir) if candidate else
                    await bridge_loader(selected, cache_dir, local=approved_local))
        report["tested_bridge"] = bridge_summary(resource.content)
        return resource
    report["runtime_profile"] = ("source-attested local bridge or identical Release download via production loader"
                                 if local else "production Release download; no source-build attestation")
    data = directory / "managed"
    (data / "data").mkdir(parents=True)
    shutil.copytree(cache / "libs", data / "data/libs")
    (data / ".managed-version").write_text(version, encoding="ascii")
    # Cache OS locks persist by design. Keep those writes inside the private owner
    # root, never mutate the parent phase's hash-bound official input directory.
    # Paths are constructor arguments now: the plugin exposes no path settings,
    # so callers that need a private location pass it directly.
    private_artifacts = directory / 'artifacts'
    shutil.copytree(cache / 'artifacts', private_artifacts)
    diagnostics = startup_diagnostics_helper()
    process_evidence = {}
    process_evidence['health_observations'] = report.setdefault('health_observations', [])
    ObservedStandalone = diagnostics.observed_standalone_class(runtime_module, process_evidence)
    service = ObservedStandalone(OBLPConfig(oblp_standalone_version=version,
        oblp_standalone_startup_timeout=180, oblp_standalone_shutdown_timeout=8),
        cache_dir=str(private_artifacts), data_dir=str(data))
    client = bridge = None
    urls = ()
    from nonebot_plugin_onebot_luckperms.standalone import versions as live_versions
    original_live_resolver = live_versions.resolve_version
    seams = ExitStack()
    try:
        if candidate:
            actual_spec = seams.enter_context(candidate_module.activate_candidate(candidate, cache, fresh_bridge))
            if actual_spec.version != version:
                raise ValueError("Candidate version does not match parent attestation")
            bridge_loader = runtime_module.ensure_bridge_resource
            report["candidate_seam"] = "worker-only exact verified spec + fresh Jar; no production support expansion"
        runtime_module.ensure_bridge_resource = ensure_bridge_resource
        report["stage"] = "STARTUP"
        report.setdefault("stages", {})["STARTUP"] = "RUNNING"
        await service.start()
        report["stages"]["STARTUP"] = "PASS"
        report["stage"] = "BEHAVIOR"
        report["stages"]["BEHAVIOR"] = "RUNNING"
        report["owned_pid"] = service._process.pid
        urls = (service.rest_url, service.bridge_url)
        client = LuckPermsClient(service.rest_url, service.rest_api_key)
        bridge = EditorBridgeClient(service.bridge_url, service.bridge_key)
        health = await candidate_module.candidate_health(bridge, version) if candidate else await bridge.health()
        assert health["luckPermsVersion"] == version and health["profile"] == "lp-" + version
        await helper.permission_cycle(client, service, report)
        user = str(uuid4())
        ctx = ContextSet.from_dict({"group_id": uuid4().hex})
        node = PermissionNode("oblp.ci." + uuid4().hex, expiry=int(time.time()) + 4, contexts=ctx)
        await client.add_nodes("user", user, [node])
        stored = [n for n in await client.get_nodes("user", user) if n.key == node.key]
        assert len(stored) == 1 and stored[0].expiry == node.expiry and stored[0].contexts == ctx
        assert (await client.check(user, node.key, QueryOptions(contexts=ctx))).allowed
        await asyncio.sleep(max(0, node.expiry - time.time()) + 1)
        assert not (await client.check(user, node.key, QueryOptions(contexts=ctx))).allowed
        report["expiry_and_context_raw_readback"] = "PASS"
        report["stages"]["BEHAVIOR"] = "PASS"
    finally:
        primary_failure = sys.exc_info()[0] is not None
        try:
            failed_stage = report.get("stage")
            if report.get("stages", {}).get(failed_stage) == "RUNNING":
                report["stages"][failed_stage] = "FAIL"
            report.setdefault("stages", {})["CLEANUP"] = "RUNNING"
            errors = await close_all((bridge, client, service))
            pending = {task for task in _PENDING_CLEANUP if not task.done()}
            if pending:
                _, remaining = await asyncio.wait(pending, timeout=10)
                assert not remaining, "Owned cleanup pending"
            if service._process:
                report["owned_exit_code"] = service._process.returncode
                assert service._process.returncode is not None and not service._process.alive
            if urls:
                await helper.assert_closed(service, urls)
            if errors:
                report["cleanup_errors"] = errors
                raise RuntimeError("Owned runtime cleanup failed")
            report["owned_pid_reaped_ports_closed"] = "PASS"
            report["stages"]["CLEANUP"] = "PASS"
        except BaseException as error:
            report["stages"]["CLEANUP"] = "FAIL"
            report["cleanup_failure_class"] = type(error).__name__
            if not primary_failure:
                raise
        finally:
            seams.close()
            live_versions.resolve_version = original_live_resolver
            runtime_module.resolve_version = original_runtime_resolver
            runtime_module.ensure_bridge_resource = original_runtime_loader
            try:
                report["startup_diagnostics"] = diagnostics.snapshot(process_evidence)
                report["startup_diagnostics"]["stage"] = report.get("stage")
                if "tested_bridge" in report:
                    report["startup_diagnostics"]["tested_bridge_sha256"] = report["tested_bridge"]["sha256"]
            except Exception as error:
                report["startup_diagnostics"] = {"source": "JVM stream observation",
                                                 "observer_failure_class": type(error).__name__}


def validate_worker_root():
    directory = Path.cwd().resolve()
    marker = directory / ".ci-runtime-owner"
    token = os.environ.get("OBLP_CI_WORKER_TOKEN", "")
    expected = os.environ.get("OBLP_CI_WORKER_ROOT", "")
    if (not expected or Path(expected).absolute() != directory
            or not directory.name.startswith("ci-runtime-") or marker.is_symlink()
            or not marker.is_file() or len(token) != 32
            or marker.read_text("ascii") != token):
        raise ValueError("Runtime worker requires a parent-created private root marker")
    return directory


def candidate_helper():
    name = "_oblp_ci_candidate"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts/ci-candidate.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def worker(version, cache, result_path, fresh_bridge=None, candidate=None):
    validate_worker_root()
    report = {"version": version, "status": "FAIL"}
    try:
        asyncio.run(runtime_case(version, cache, Path.cwd(), report, fresh_bridge, candidate))
        report["status"] = "PASS"
    except BaseException as error:
        report["error_type"] = type(error).__name__  # no credentials or HTTP payloads
        for stage, status in report.get("stages", {}).items():
            if status == "RUNNING":
                report["stages"][stage] = "FAIL"
                report["stage"] = stage
        if type(error).__name__ in {"ManagedStandaloneError", "ManagedProcessError"}:
            report["lifecycle_error"] = str(error)  # these production errors are payload-free
        if (os.environ.get("OBLP_CI_DEBUG_TRACEBACK") == "1"
                or os.environ.get("RUNNER_DEBUG") == "1"
                or os.environ.get("ACTIONS_STEP_DEBUG", "").strip().lower() == "true"):
            # Opt-in, stderr only. It never enters the JSON report, but the
            # worker's stderr is captured into the uploaded *.log, so treat an
            # enabled run as publishing the traceback. Used to diagnose a stage.
            # RUNNER_DEBUG is the one debug marker GitHub exports to step
            # processes, so `gh run rerun <id> --debug` needs no repository
            # setting; ACTIONS_STEP_DEBUG only raises the runner's own verbosity.
            import traceback
            traceback.print_exc()
    try:
        result_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    except Exception as error:
        report["result_write_failure_class"] = type(error).__name__
        report["status"] = "FAIL"
    try:
        safe_print(RESULT_PREFIX + json.dumps(report))
    except Exception:
        return 1  # Do not replace the leaf error with a console payload.
    return 0 if report["status"] == "PASS" else 1


def run_runtime(version, prepared, output, fresh_bridge=None, candidate=None):
    home = managed_helper().cache_home()
    home.mkdir(parents=True, exist_ok=True)
    attestation = None
    if fresh_bridge:
        fresh_bridge = test_bridge_helper().reject_links(fresh_bridge)
        receipt_path = Path(candidate) if candidate else fresh_bridge.with_suffix(".source.json")
        attestation = json.loads(test_bridge_helper().bounded_bytes(receipt_path, 65536))
        sha, size = attestation.get("bridge_sha256"), attestation.get("bridge_size")
        if (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha)
                or type(size) is not int or not 0 < size <= 8 * 1024 * 1024
                or attestation.get("source_sha256") != test_bridge_helper().source_sha256()):
            raise ValueError("Fresh build source receipt missing or changed")
        if fresh_bridge.exists() and (fresh_bridge.stat().st_size != size or digest(fresh_bridge) != sha):
            raise ValueError("Fresh build bytes do not match source receipt")
    elif candidate:
        raise ValueError("Candidate requires explicit fresh bridge path")
    mode = "fresh-runtime"
    with tempfile.TemporaryDirectory(prefix="ci-runtime-", dir=home) as directory:
        token = uuid4().hex
        (Path(directory) / ".ci-runtime-owner").write_text(token, encoding="ascii")
        env = managed_helper().child_environment(Path(directory))
        env["OBLP_CI_WORKER_TOKEN"] = token
        env["OBLP_CI_WORKER_ROOT"] = str(Path(directory).resolve())
        # Child processes are built from a strict allowlist, so the diagnosis
        # switch has to be forwarded explicitly; otherwise the worker never sees
        # it and the traceback stays suppressed. Report which markers exist, by
        # name only, so a missing one is visible without another cycle.
        markers = sorted(name for name in
                         ("OBLP_CI_DEBUG_TRACEBACK", "RUNNER_DEBUG", "ACTIONS_STEP_DEBUG")
                         if os.environ.get(name))
        print("ci-debug-markers=" + (",".join(markers) if markers else "none"))
        for name in ("OBLP_CI_DEBUG_TRACEBACK", "RUNNER_DEBUG", "ACTIONS_STEP_DEBUG"):
            if os.environ.get(name):
                env[name] = os.environ[name]
        if attestation is not None:
            env["OBLP_CI_FRESH_BRIDGE_SHA256"] = attestation["bridge_sha256"]
            env["OBLP_CI_FRESH_BRIDGE_SIZE"] = str(attestation["bridge_size"])
            env["OBLP_CI_SOURCE_SHA256"] = attestation["source_sha256"]
        env["JAVA_TOOL_OPTIONS"] = "-Xmx256m -XX:ActiveProcessorCount=2"
        env['PYTHONIOENCODING'] = 'utf-8'
        result_path = output / (mode + ".json")
        command = [sys.executable, str(Path(__file__).resolve()), "--runtime-worker", "--version", version,
                   "--cache", str(prepared), "--output", str(result_path)]
        if fresh_bridge:
            command += ["--fresh-bridge", str(fresh_bridge)]
        if candidate:
            private_candidate = Path(directory) / "candidate.json"
            shutil.copyfile(candidate, private_candidate)
            env["OBLP_CI_CANDIDATE_SHA256"] = hashlib.sha256(private_candidate.read_bytes()).hexdigest()
            command += ["--candidate", str(private_candidate)]
        # No download/runtime deadline; readiness and finally owned-JVM cleanup remain bounded.
        cli(command, cwd=directory, env=env, timeout=None, log=output / (mode + ".log"))
        result = json.loads(result_path.read_text("utf-8"))
        assert result["status"] == "PASS"
        return result


SUITES = ('BridgeTests', 'RealtimeSafetyTests', 'ProfileTests', 'AbiLinkageTests', 'LifecycleTests', 'StorageOutcomeTests')
PHASES = ('prepare', 'build', 'runtimefresh', 'finalize')


def suite_summary(output):
    """Require every real main's positive stdout count and zero exit, not any PASS substring."""
    items = json.loads((output / 'java-suites.json').read_text('utf-8-sig'))
    if not isinstance(items, list) or [x.get('suite') for x in items] != list(SUITES):
        raise ValueError('Missing or duplicate Java suites')
    for item in items:
        lines = item.get('stdout', [])
        passes = [re.match(r'^PASS (\d+)(?: exact official method/constructor refs \+ (\d+) field refs)?(?:\s|$)', line) for line in lines]
        passes = [m for m in passes if m]
        count = sum(int(n or 0) for n in passes[0].groups()) if len(passes) == 1 else 0
        if (count <= 0 or type(item.get('checks')) is not int or item['checks'] != count
                or item.get('exit_code') != 0 or item.get('result') != 'PASS'):
            raise ValueError('Java suite failed or missing positive raw PASS evidence')
    if not (output / 'official-abi-refs.txt').read_text('utf-8-sig').strip():
        raise ValueError('Missing official ABI references')
    return items


def tree_hashes(root):
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError('Invalid phase input directory')
    result = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise ValueError('Phase input symlink')
        if path.is_file():
            result[str(path.relative_to(root))] = digest(path)
    if not result:
        raise ValueError('Empty phase inputs')
    return result


def source_hashes():
    return {'src': tree_hashes(ROOT / 'java-editor-bridge/src'),
            'build': digest(ROOT / 'java-editor-bridge/build.ps1'),
            'orchestrators': {name: digest(ROOT / 'scripts' / name) for name in ('ci-compatibility.py', 'ci-candidate.py', 'startup-diagnostics.py', 'test-only-bridge.py')}}


def save_state(output, state):
    raw = json.dumps(state, sort_keys=True, separators=(',', ':')).encode()
    envelope = {'sha256': hashlib.sha256(raw).hexdigest(), 'state': state}
    (output / 'phase-state.json').write_text(json.dumps(envelope, indent=2), encoding='utf-8')
    report = state['report']
    (Path(state['attempt']) / 'results.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    (output / 'results.json').write_text(json.dumps(report, indent=2), encoding='utf-8')


def load_state(output, channel, cache):
    path = output / 'phase-state.json'
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError('Missing bounded parent phase state')
    env = json.loads(path.read_text('utf-8'))
    state = env['state']
    raw = json.dumps(state, sort_keys=True, separators=(',', ':')).encode()
    if hashlib.sha256(raw).hexdigest() != env['sha256']:
        raise ValueError('Parent phase state SHA mismatch')
    if state['channel'] != channel or state['cache'] != str(cache):
        raise ValueError('Phase channel/cache mismatch')
    attempt = Path(state['attempt'])
    if attempt.parent != output or not attempt.name.startswith('attempt-') or attempt.is_symlink():
        raise ValueError('Invalid parent attempt root')
    prepared = Path(state['prepared'])
    if not prepared.is_relative_to(cache) or prepared.resolve() != prepared.absolute():
        raise ValueError('Prepared inputs are outside parent cache')
    if state['inputs'] != tree_hashes(prepared) or state['source'] != source_hashes():
        raise ValueError('Phase input/source SHA mismatch')
    for name, sha in state.get('outputs', {}).items():
        if digest(attempt / name) != sha:
            raise ValueError('Phase compiled/evidence SHA mismatch')
    if channel == 'latest':
        manifest = Path(state['prepared']) / 'candidate.json'
        spec = candidate_helper().read_candidate(manifest, Path(state['prepared']))
        data = json.loads(manifest.read_text('utf-8'))
        if (spec.version != state['report']['version'] or data['snapshot'] != state['report']['snapshot']
                or state.get('outputs') and data.get('bridge_sha256') != state['report']['build']['sha256']):
            raise ValueError('Phase candidate snapshot/version/bridge mismatch')
    elif state['report']['version'] != channel:
        raise ValueError('Phase exact version mismatch')
    return state


def require_runtime(result, sha=None):
    if (result.get('status') != 'PASS' or any(result.get('stages', {}).get(s) != 'PASS'
            for s in ('STARTUP', 'BEHAVIOR', 'CLEANUP'))
            or result.get('owned_pid_reaped_ports_closed') != 'PASS'
            or result.get('expiry_and_context_raw_readback') != 'PASS'):
        raise ValueError('Missing real runtime stages or cleanup evidence')
    if sha is not None and result.get('tested_bridge', {}).get('sha256') != sha:
        raise ValueError('Runtime bridge SHA mismatch')


def phase_main(args):
    channel = args.version
    cache, output = args.cache.absolute(), args.output.absolute()
    if channel != 'latest':
        versions_module().resolve_version(channel)  # reject before filesystem IO
    output.mkdir(parents=True, exist_ok=True)
    state = None
    try:
        if args.phase == 'prepare':
            if (output / 'phase-state.json').exists():
                raise ValueError('Preparation already exists; new run needs new output root')
            attempt = output / ('attempt-' + uuid4().hex)
            attempt.mkdir()
            report = {'channel': channel, 'status': 'INCOMPLETE', 'stage': 'PREPARE',
                      'stages': {s: 'NOT_RUN' for s in candidate_helper().STAGES},
                      'production_support_expanded': False, 'attempt_directory': str(attempt)}
            if channel == 'latest':
                report['stage'] = 'DISCOVERY'
                snapshot = candidate_helper().discover_latest()
                report['stages']['DISCOVERY'] = 'PASS'
                report['stage'] = 'PREPARE'
                prepared, spec, evidence = candidate_helper().prepare_candidate(cache, snapshot)
                report['snapshot'] = candidate_helper().asdict(snapshot)
                version = spec.version
            else:
                version = channel
                prepared, evidence = prepare(version, cache)
            report.update(version=version, preparation=evidence)
            report['stages'].update(DISCOVERY='PASS', PREPARE='PASS')
            state = {'channel': channel, 'cache': str(cache), 'prepared': str(prepared),
                     'attempt': str(attempt), 'source': source_hashes(), 'inputs': tree_hashes(prepared),
                     'completed': ['prepare'], 'report': report}
        else:
            state = load_state(output, channel, cache)
            report, attempt, prepared = state['report'], Path(state['attempt']), Path(state['prepared'])
            version = report['version']
            if report['status'] == 'FAIL' or args.phase in state['completed']:
                raise ValueError('Failed or already executed phase cannot replay')
            prerequisites = {'build': 'prepare', 'runtimefresh': 'build', 'finalize': 'runtimefresh'}
            if prerequisites[args.phase] not in state['completed']:
                raise ValueError('Missing required prior phase')
            if args.phase == 'build':
                report['stage'] = 'COMPILE'
                if channel == 'latest':
                    _, evidence = candidate_helper().build_candidate(prepared, attempt, version)
                else:
                    evidence = build(version, prepared, attempt)
                if state['source'] != source_hashes():
                    raise ValueError('Sources changed during build')
                current_inputs = tree_hashes(prepared)
                for name, sha in state['inputs'].items():
                    if name != 'candidate.json' and current_inputs.get(name) != sha:
                        raise ValueError('Official inputs changed during build')
                if channel == 'latest':
                    data = json.loads((prepared / 'candidate.json').read_text('utf-8'))
                    if data['snapshot'] != report['snapshot'] or data['spec']['version'] != version or data.get('bridge_sha256') != evidence['sha256']:
                        raise ValueError('Candidate snapshot/version/bridge changed during build')
                fresh = attempt / f'editor-bridge-1.0.0-lp-{version}.jar'
                if digest(fresh) != evidence['sha256']:
                    raise ValueError('Fresh packaged output SHA mismatch')
                report['java_suites'] = suite_summary(attempt)
                report['build'] = evidence
                report['stages'].update(COMPILE='PASS', ABI='PASS')
                state['inputs'] = tree_hashes(prepared)  # candidate gains fresh bridge attestation
                names = [f'editor-bridge-1.0.0-lp-{version}.jar', 'java-suites.json', 'test-results.txt', 'official-abi-refs.txt', 'production-javap.txt']
                state['outputs'] = {name: digest(attempt / name) for name in names}
            elif args.phase == 'runtimefresh':
                report['stage'] = 'STARTUP'
                fresh = attempt / f'editor-bridge-1.0.0-lp-{version}.jar'
                manifest = prepared / 'candidate.json' if channel == 'latest' else None
                result = run_runtime(version, prepared, attempt, fresh, candidate=manifest)
                require_runtime(result, report['build']['sha256'])
                report['runtime'] = result
                name = 'fresh-runtime.json'
                if json.loads((attempt / name).read_text('utf-8')) != result:
                    raise ValueError('Runtime raw result differs from returned evidence')
                state['outputs'][name] = digest(attempt / name)
                report['stages'].update(result['stages'])
            elif args.phase == 'finalize':
                required = {'prepare', 'build', 'runtimefresh'}
                if not required.issubset(state['completed']) or any(report['stages'][s] != 'PASS' for s in candidate_helper().STAGES):
                    raise ValueError('Required phases did not all pass')
                suite_summary(attempt)
                require_runtime(report['runtime'], report['build']['sha256'])
                report['release_resources'] = 'not embedded; published production downloads are independently unit-tested, not claimed by this run'
                report['status'] = 'PASS'
            state['completed'].append(args.phase)
        save_state(output, state)
        safe_print(RESULT_PREFIX + json.dumps(state['report']))
        return 0
    except BaseException as error:
        if state is None:
            if 'report' not in locals():
                report = {'channel': channel, 'stage': args.phase.upper(),
                          'stages': {s: 'NOT_RUN' for s in candidate_helper().STAGES}}
            report.update(status='FAIL', error_type=type(error).__name__)
            if report['stage'] in report['stages']:
                report['stages'][report['stage']] = 'FAIL'
            (output / 'results.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
        else:
            report = state['report']
            report.update(status='FAIL', error_type=type(error).__name__)
            build_log = Path(state['attempt']) / 'build.log'
            abi_entered = args.phase == 'build' and build_log.is_file() and 'OBLP_CI_STAGE=ABI' in log_text(build_log)
            if abi_entered or isinstance(error, candidate_helper().CandidateBuildError) and error.stage == 'ABI':
                report['stages']['COMPILE'] = 'PASS'
                report['stage'] = 'ABI'
            suite_path = Path(state['attempt']) / 'java-suites.json'
            if args.phase == 'build' and suite_path.is_file():
                try:
                    report['java_suites'] = json.loads(suite_path.read_text('utf-8-sig'))
                except (OSError, ValueError) as evidence_error:
                    report['suite_evidence_error'] = type(evidence_error).__name__
            if report.get('stage') in report['stages']:
                report['stages'][report['stage']] = 'FAIL'
            runtime_path = Path(state['attempt']) / 'fresh-runtime.json'
            if runtime_path.exists() and args.phase == 'runtimefresh':
                try:
                    report['runtime'] = json.loads(runtime_path.read_text('utf-8'))
                    report['stages'].update(report['runtime'].get('stages', {}))
                except (OSError, ValueError) as evidence_error:
                    report['runtime_evidence_error'] = type(evidence_error).__name__
            save_state(output, state)
        safe_print(RESULT_PREFIX + json.dumps(report))
        return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--phase", choices=PHASES)
    parser.add_argument("--runtime-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--fresh-bridge", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--candidate", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.phase:
        if args.runtime_worker or args.candidate or args.fresh_bridge or args.prepare_only:
            raise ValueError('Phase CLI cannot be combined with worker or prepare-only flags')
        return phase_main(args)
    if args.version == "latest" and not args.runtime_worker:
        return candidate_helper().main(argv)
    cache, output = args.cache.absolute(), args.output.absolute()
    if args.candidate:
        if not args.runtime_worker:
            raise ValueError("Candidate spec is worker-only")
        validate_worker_root()
        candidate_helper().validate_worker_candidate(args.candidate)
        version = candidate_helper().read_candidate(args.candidate, cache).version
        if args.version != version:
            raise ValueError("Worker candidate version mismatch")
    else:
        version = versions_module().resolve_version(args.version).version
    if args.runtime_worker:
        return worker(version, cache, output, args.fresh_bridge, args.candidate)
    output.mkdir(parents=True, exist_ok=True)
    report = {"version": version, "status": "FAIL", "build": "NOT_RUN", "runtime": "NOT_RUN",
              "stage": "PREPARE", "stages": {name: "NOT_RUN" for name in candidate_helper().STAGES}}
    report["stages"]["DISCOVERY"] = "PASS"
    try:
        prepared, report["preparation"] = prepare(version, cache)
        report["stages"]["PREPARE"] = "PASS"
        if not args.prepare_only:
            report["stage"] = "COMPILE"
            report["build"] = build(version, prepared, output)
            report['java_suites'] = suite_summary(output)
            report["stages"].update(COMPILE="PASS", ABI="PASS")
            report["stage"] = "STARTUP"
            report["runtime"] = run_runtime(version, prepared, output, output / f"editor-bridge-1.0.0-lp-{version}.jar")
            require_runtime(report['runtime'], report['build']['sha256'])
            report["stages"].update(report["runtime"].get("stages", {}))
            assert report["runtime"]["tested_bridge"]["sha256"] == report["build"]["sha256"]
            report["resource_comparison"] = "fresh source Jar actually run; no embedded assets; production published download tests independent"
        report['status'] = 'INCOMPLETE' if args.prepare_only else 'PASS'
        if not args.prepare_only and any(report['stages'][s] != 'PASS' for s in candidate_helper().STAGES):
            raise ValueError('Required stages did not all pass')
    except BaseException as error:
        report['status'] = 'FAIL'
        report["error_type"] = type(error).__name__
        report["stages"][report["stage"]] = "FAIL"
    (output / "results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    safe_print(RESULT_PREFIX + json.dumps(report))
    return 0 if report['status'] in ('PASS', 'INCOMPLETE') else 1


if __name__ == "__main__":
    raise SystemExit(main())
