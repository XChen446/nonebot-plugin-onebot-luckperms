"""Pinned compatibility acceptance (no deployment, dispatch or public editor).

Preparation creates, copies and removes stopped official linux/amd64 containers;
no image is started and no Jar preload command is executed. Docker daemon and
pwsh/JDK must already be installed (ubuntu-24.04 hosted runners include pwsh).
Build tests use fresh source classes. Fresh managed acceptance installs that
validated Jar through a worker-only resource seam; a separate bundled smoke
uses the normal resource loader. Different compiler bytecode is allowed; class
cap is Java 21. Runtime owns one private JVM and always awaits its cleanup.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4
import zipfile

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


def cli(argv, *, cwd=None, env=None, timeout=180, log=None):
    # Timeout applies only to synchronous leaf CLIs (Docker or java -version),
    # never the Python managed owner or pwsh build with descendant JVMs.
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


def image_reference(pin):
    return f"{pin.registry}/{pin.repository}@{pin.index_digest}"


def copy_official(pin, jar, libs, executor=cli):
    image = image_reference(pin)
    # Prefer an already downloaded exact immutable index; never trust a tag.
    try:
        info = json.loads(executor(["docker", "image", "inspect", image]))[0]
    except RuntimeError:
        executor(["docker", "pull", "--platform", "linux/amd64", image], timeout=600)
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
    env = dict(os.environ, JAVA_TOOL_OPTIONS="-Xmx256m -XX:ActiveProcessorCount=2")
    toolchain = {name: executor([name, "-version"], env=env, timeout=10).strip()
                 for name in ("java", "javac")}
    executor(["pwsh", "-NoProfile", "-File", str(ROOT / "java-editor-bridge/build.ps1"),
              "-LpVersion", version, "-LpCache", str(cache), "-OfficialLibs", str(cache / "libs")],
             cwd=ROOT, env=env, timeout=None, log=output / "build.log")
    artifact = ROOT / f"java-editor-bridge/target/lp-{version}/editor-bridge-1.0.0-lp-{version}.jar"
    evidence = bridge_summary(artifact.read_bytes())
    evidence["toolchain"] = toolchain
    shutil.copyfile(artifact, output / artifact.name)
    for name in ("test-results.txt", "official-abi-refs.txt", "production-javap.txt"):
        shutil.copyfile(artifact.parent / name, output / name)
    return evidence


def managed_helper():
    spec = importlib.util.spec_from_file_location("_ci_managed_bootstrap", ROOT / "scripts/test-managed.py")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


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
    helper = managed_helper()
    helper.bootstrap(directory)
    from nonebot_plugin_onebot_luckperms.config import OBLPConfig
    from nonebot_plugin_onebot_luckperms.standalone.runtime import ManagedStandalone, _PENDING_CLEANUP
    from nonebot_plugin_onebot_luckperms.standalone.loader import load_bridge_resource, BridgeResource, _validate_jar
    import nonebot_plugin_onebot_luckperms.standalone.runtime as runtime_module
    from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient, PermissionNode, ContextSet, QueryOptions
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
    original_runtime_resolver = runtime_module.resolve_version
    original_runtime_loader = runtime_module.load_bridge_resource
    # Production calls stay unchanged; candidate seams exist only in this worker.
    if candidate:
        candidate_module = candidate_helper()
        candidate_module.validate_worker_candidate(candidate)
        candidate_spec = candidate_module.read_candidate(candidate, cache, live=True)
        manifest_data = json.loads(Path(candidate).read_text("utf-8"))
        if not fresh_bridge or manifest_data.get("bridge_sha256") != digest(fresh_bridge):
            raise ValueError("Candidate fresh Jar does not match parent build attestation")
        if candidate_spec.version != version or not fresh_bridge:
            raise ValueError("Candidate worker requires exact verified spec and fresh bridge")
        shipped = BridgeResource("editor-bridge-lp-" + version + ".jar", digest(fresh_bridge), fresh_bridge.read_bytes())
        original_resolver = runtime_module.resolve_version
        runtime_module.resolve_version = lambda selected: candidate_spec if selected == version else original_resolver(selected)
        report["candidate_seam"] = "worker-only verified spec + fresh Jar; production resolver/health contracts unchanged"
    else:
        shipped = load_bridge_resource(version)
        report["bundled_bridge"] = bridge_summary(shipped.content)
    if fresh_bridge:
        raw = fresh_bridge.read_bytes()
        _validate_jar(raw)
        report["tested_bridge"] = bridge_summary(raw)
        fresh = BridgeResource(shipped.filename, hashlib.sha256(raw).hexdigest(), raw)
        # Controlled test resource seam ONLY: official core, REST, permission
        # client, owned Java process and authenticated readiness remain real.
        runtime_module.load_bridge_resource = lambda selected: fresh if selected == version else load_bridge_resource(selected)
        report["runtime_profile"] = "fresh source bridge via worker-only validated resource seam; no production resource changes"
    else:
        report["tested_bridge"] = bridge_summary(shipped.content)
        report["runtime_profile"] = "bundled bridge smoke; no public editor"
    data = directory / "managed"
    (data / "data").mkdir(parents=True)
    shutil.copytree(cache / "libs", data / "data/libs")
    (data / ".managed-version").write_text(version, encoding="ascii")
    class ObservedStandalone(ManagedStandalone):
        async def _health(self, session, url, key):
            # Observe real response status without an extra request, payload log,
            # authentication bypass or changing production acceptance decisions.
            owner_report = report
            label = "rest" if url == self._rest_url else "bridge"
            class ObservedSession:
                def get(self, *args, **kwargs):
                    request = session.get(*args, **kwargs)
                    class Context:
                        async def __aenter__(self):
                            response = await request.__aenter__()
                            observed = owner_report.setdefault("health_observations", [])
                            if len(observed) < 200:
                                observed.append({"endpoint": label, "status": response.status})
                            return response
                        async def __aexit__(self, *exc):
                            return await request.__aexit__(*exc)
                    return Context()
            return await super()._health(ObservedSession(), url, key)
    service = ObservedStandalone(OBLPConfig(oblp_standalone_version=version,
        oblp_standalone_cache_dir=str(cache / "artifacts"), oblp_standalone_data_dir=str(data),
        oblp_standalone_startup_timeout=180, oblp_standalone_shutdown_timeout=8))
    client = bridge = None
    urls = ()
    try:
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
        runtime_module.resolve_version = original_runtime_resolver
        runtime_module.load_bridge_resource = original_runtime_loader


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
        asyncio.run(asyncio.wait_for(runtime_case(version, cache, Path.cwd(), report, fresh_bridge, candidate), 240))
        report["status"] = "PASS"
    except BaseException as error:
        report["error_type"] = type(error).__name__  # no credentials or HTTP payloads
        for stage, status in report.get("stages", {}).items():
            if status == "RUNNING":
                report["stages"][stage] = "FAIL"
                report["stage"] = stage
        if type(error).__name__ in {"ManagedStandaloneError", "ManagedProcessError"}:
            report["lifecycle_error"] = str(error)  # these production errors are payload-free
    result_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(RESULT_PREFIX + json.dumps(report))
    return 0 if report["status"] == "PASS" else 1


def run_runtime(version, prepared, output, fresh_bridge=None, candidate=None):
    home = managed_helper().cache_home()
    home.mkdir(parents=True, exist_ok=True)
    mode = "fresh-runtime" if fresh_bridge else "bundled-runtime"
    with tempfile.TemporaryDirectory(prefix="ci-runtime-", dir=home) as directory:
        token = uuid4().hex
        (Path(directory) / ".ci-runtime-owner").write_text(token, encoding="ascii")
        env = managed_helper().child_environment(Path(directory))
        env["OBLP_CI_WORKER_TOKEN"] = token
        env["OBLP_CI_WORKER_ROOT"] = str(Path(directory).resolve())
        env["JAVA_TOOL_OPTIONS"] = "-Xmx256m -XX:ActiveProcessorCount=2"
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
        # Cooperative worker timeout + finally owned-JVM cleanup; never hard kill its parent.
        cli(command, cwd=directory, env=env, timeout=None, log=output / (mode + ".log"))
        result = json.loads(result_path.read_text("utf-8"))
        assert result["status"] == "PASS"
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--runtime-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--fresh-bridge", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--candidate", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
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
            report["stages"].update(COMPILE="PASS", ABI="PASS")
            report["stage"] = "STARTUP"
            report["runtime"] = run_runtime(version, prepared, output, output / f"editor-bridge-1.0.0-lp-{version}.jar")
            report["stages"].update(report["runtime"].get("stages", {}))
            report["bundled_smoke"] = run_runtime(version, prepared, output)
            assert report["runtime"]["tested_bridge"]["sha256"] == report["build"]["sha256"]
            report["resource_comparison"] = "fresh source Jar actually run + independent bundled smoke; no semantic equivalence inferred from entries/hashes"
        report["status"] = "PASS"
    except BaseException as error:
        report["error_type"] = type(error).__name__
        report["stages"][report["stage"]] = "FAIL"
    (output / "results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(RESULT_PREFIX + json.dumps(report))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
