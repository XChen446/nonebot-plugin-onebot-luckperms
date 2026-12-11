"""CI-only dynamic latest snapshot; never updates production pins or resources.

Official TLS metadata/tag discovery is TOFU for this run, not production approval.
REST remains the reviewed fixed REST release, not a dynamically selected latest.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
STAGES = ("DISCOVERY", "PREPARE", "COMPILE", "ABI", "STARTUP", "BEHAVIOR", "CLEANUP")


def source_module(name, filename):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def compatibility():
    return source_module("_candidate_compatibility", "ci-compatibility.py")


def upstream():
    return source_module("_candidate_upstream", "check-upstream.py")


@dataclass(frozen=True)
class CandidateSnapshot:
    version: str
    revision: str
    index_digest: str
    manifest_digest: str
    config_digest: str
    layer_digest: str
    compressed_size: int
    discovery: dict
    rootfs_diff_ids: tuple = ()


def copy_layer(manifest, image):
    """Map non-empty OCI history to layers; never guess a layer number."""
    u = upstream()
    layers, history = manifest.get("layers"), image.get("history")
    if not isinstance(layers, list) or not isinstance(history, list):
        raise ValueError("Missing snapshot layers/history")
    real = [item for item in history if isinstance(item, dict) and not item.get("empty_layer", False)]
    diff_ids = image.get("rootfs", {}).get("diff_ids", [])
    if len(real) != len(layers) or len(diff_ids) != len(layers):
        raise ValueError("Snapshot history/layer mismatch")
    matches = [i for i, item in enumerate(real)
               if str(item.get("created_by", "")).startswith("COPY ")
               and "luckperms-standalone.jar" in str(item.get("created_by", ""))]
    if len(matches) != 1:
        raise ValueError("Ambiguous official Standalone COPY layer")
    layer = layers[matches[0]]
    if (not isinstance(layer, dict) or layer.get("mediaType") not in {
            "application/vnd.oci.image.layer.v1.tar+gzip", "application/vnd.docker.image.rootfs.diff.tar.gzip"}
            or type(layer.get("size")) is not int or not 0 < layer["size"] <= compatibility().MAX_JAR
            or "urls" in layer or "data" in layer):
        raise ValueError("Invalid official COPY layer")
    u.digest(layer.get("digest"))
    return layer


async def _discover(transport):
    u = upstream()
    latest, versions = u.load_versions()
    report = await u.probe(transport, latest, versions)
    if (report.get("status") == "INFRA_FAILURE" or not report.get("digest_verified")
            or report.get("revision") != report.get("metadata_revision")):
        raise ValueError("Official candidate discovery failed")
    # MATCHED, digest drift and unknown are all candidates, never support decisions.
    raw, _ = await transport.get(u.TOKEN_URL, limit=u.MAX_TOKEN)
    token = u.object_json(raw).get("token")
    if not isinstance(token, str) or not token:
        raise ValueError("Invalid anonymous registry token")
    raw, header = await transport.get(u.REGISTRY_URL + "/manifests/" + report["manifest_digest"], token=token)
    u.verify_raw(raw, report["manifest_digest"])
    if header not in (None, report["manifest_digest"]):
        raise ValueError("Fixed snapshot manifest header drift")
    manifest = u.oci_object(raw, u.MANIFEST_TYPES)
    config = u.descriptor(manifest.get("config"), u.CONFIG_TYPES)
    if config["digest"] != report["config_digest"]:
        raise ValueError("Fixed snapshot config drift")
    raw, _ = await transport.get(u.REGISTRY_URL + "/blobs/" + config["digest"], token=token, blob=True)
    u.verify_raw(raw, config["digest"], config["size"])
    image = u.object_json(raw)
    if (image.get("architecture") != "amd64" or image.get("os") != "linux"
            or image.get("config", {}).get("Labels", {}).get("org.opencontainers.image.revision") != report["revision"]):
        raise ValueError("Fixed snapshot provenance drift")
    layer = copy_layer(manifest, image)
    return CandidateSnapshot(report["version"], report["revision"], report["digest"],
                             report["manifest_digest"], config["digest"], layer["digest"], layer["size"], report,
                             tuple(image["rootfs"]["diff_ids"]))


def discover_latest():
    """Resolve official metadata anew on every run; never trust the latest alias."""
    async def run():
        import aiohttp
        # Candidate discovery/preparation is download IO, not the independent
        # bounded readonly check-upstream feature. Never inherit its probe budget.
        u = upstream()
        budget = u.ReadRetryBudgetAsync(timeout=None)
        async with aiohttp.ClientSession(trust_env=False, auto_decompress=False,
                timeout=aiohttp.ClientTimeout(total=None, connect=None, sock_connect=None, sock_read=None),
                cookie_jar=aiohttp.DummyCookieJar()) as session:
            return await _discover(u.Transport(session, budget=budget))
    return asyncio.run(run())


def _copy_candidate(snapshot, outer, libs, executor):
    c = compatibility()
    image = "ghcr.io/luckperms/luckperms@" + snapshot.index_digest
    try:
        info = json.loads(executor(["docker", "image", "inspect", image]))[0]
    except RuntimeError:
        executor(["docker", "pull", "--platform", "linux/amd64", image], timeout=None)
        info = json.loads(executor(["docker", "image", "inspect", image]))[0]
    # Docker classic store IDs are config digests; containerd image-store IDs
    # can be index digests. In the latter case independently match config's
    # complete RootFS diff_ids and revision rather than mislabelling ID as config.
    config_attested = info.get("Id") == snapshot.config_digest
    rootfs_attested = (bool(snapshot.rootfs_diff_ids)
        and tuple(info.get("RootFS", {}).get("Layers", ())) == tuple(snapshot.rootfs_diff_ids)
        and info.get("Config", {}).get("Labels", {}).get("org.opencontainers.image.revision") == snapshot.revision)
    if (image not in info.get("RepoDigests", []) or info.get("Os") != "linux"
            or info.get("Architecture") != "amd64" or not (config_attested or rootfs_attested)):
        raise ValueError("Docker does not attest fixed candidate snapshot")
    name = "oblp-ci-copy-" + uuid4().hex
    try:
        executor(["docker", "create", "--platform", "linux/amd64", "--name", name, image])
        executor(["docker", "cp", name + ":/opt/luckperms/luckperms-standalone.jar", str(outer)])
        executor(["docker", "cp", name + ":/opt/luckperms/data/libs/.", str(libs)])
    finally:
        executor(["docker", "rm", "-f", name])
    return {"observed_image_id": info["Id"], "config_digest": snapshot.config_digest,
            "config_identity_attested": config_attested, "rootfs_revision_attested": rootfs_attested,
            "observed_rootfs_diff_ids": info.get("RootFS", {}).get("Layers", []),
            "observed_repo_digests": info["RepoDigests"],
            "verification": "official TLS revision + fixed index/config + Docker cp actual Jar SHA256; COPY layer bytes not independently hashed"}


def prepare_candidate(cache, snapshot, executor=None):
    """Return (prepared directory, CI-only VersionSpec, evidence)."""
    c, v = compatibility(), compatibility().versions_module()
    executor = executor or c.cli
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    # Unique per run, including latest == current known release.
    target = Path(tempfile.mkdtemp(prefix="ci-candidate-", dir=cache))
    libs = target / "libs"
    libs.mkdir()
    outer, rest = target / "luckperms-standalone.jar", target / "luckperms-rest-api-v1.jar"
    provenance = {"standalone": _copy_candidate(snapshot, outer, libs, executor)}
    pin = v.ArtifactPin("ghcr.io", "luckperms/luckperms", snapshot.index_digest,
        snapshot.manifest_digest, snapshot.layer_digest, snapshot.compressed_size,
        "opt/luckperms/luckperms-standalone.jar", c.digest(outer), outer.stat().st_size)
    spec = v.VersionSpec(snapshot.version, pin, v.resolve_version("5.5.93").rest)
    provenance["rest"] = c.copy_official(spec.rest, rest, None, executor)
    internal_hash = c.extract_internal(outer, target / "luckperms-internal.jar")
    artifacts = target / "artifacts"
    artifacts.mkdir()
    for p, jar in ((pin, outer), (spec.rest, rest)):
        shutil.copyfile(jar, artifacts / (p.sha256 + ".jar"))
    evidence = {"version": snapshot.version, "snapshot": asdict(snapshot), "provenance": provenance,
        "outer_sha256": pin.sha256, "rest_sha256": spec.rest.sha256,
        "embedded_internal_sha256": internal_hash, "official_libraries": c.library_hashes(libs),
        "trust": "CI-only per-run TOFU snapshot; no production approval", "rest_constraint": "fixed reviewed REST release"}
    (target / "candidate.json").write_text(json.dumps({"snapshot": asdict(snapshot), "spec": asdict(spec)}, indent=2), encoding="utf-8")
    (target / "preparation.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    return target, spec, evidence


def read_candidate(path, cache, *, live=False):
    """Reconstitute pin only for a marked worker; rehash all staged official bytes."""
    c = compatibility()
    obj = upstream().object_json(Path(path).read_bytes())
    snap = CandidateSnapshot(**obj["snapshot"])
    u = upstream()
    u.semver(snap.version)
    u.revision(snap.revision)
    for value in (snap.index_digest, snap.manifest_digest, snap.config_digest, snap.layer_digest):
        u.digest(value)
    v = c.versions_module()
    if live:
        from nonebot_plugin_onebot_luckperms.standalone import versions as v
    data = obj["spec"]
    spec = v.VersionSpec(data["version"], v.ArtifactPin(**data["standalone"]), v.ArtifactPin(**data["rest"]))
    if (spec.version != snap.version or spec.standalone.repository != "luckperms/luckperms"
            or spec.standalone.index_digest != snap.index_digest or spec.standalone.manifest_digest != snap.manifest_digest
            or spec.standalone.layer_digest != snap.layer_digest
            or spec.standalone.compressed_size != snap.compressed_size
            or spec.standalone.member != "opt/luckperms/luckperms-standalone.jar"
            or spec.rest != v.resolve_version("5.5.93").rest):
        raise ValueError("Candidate snapshot/pin mismatch")
    for pin in (spec.standalone, spec.rest):
        c.verify_pin(Path(cache) / "artifacts" / (pin.sha256 + ".jar"), pin)
    return spec


def candidate_source_copy(directory, version):
    """Allowlisted Java inputs only; never copy repo/.env/installed resources."""
    upstream().semver(version)
    source, target = ROOT / "java-editor-bridge", Path(directory) / "java-editor-bridge"
    target.mkdir()
    for part in ("main", "test"):
        shutil.copytree(source / "src" / part, target / "src" / part)
    profile = target / "src/profile" / version / "java/org/oblp/editorbridge"
    profile.mkdir(parents=True)
    template = (source / "src/profile/5.5.93/java/org/oblp/editorbridge/LpProfile.java").read_text("utf-8")
    (profile / "LpProfile.java").write_text(template.replace("5.5.93", version), encoding="utf-8")
    # ProfileTests has a static rejection list: an actual future version must not
    # reject itself. Change only the isolated test fixture, not production guard.
    tests = target / "src/test/java/org/oblp/editorbridge/ProfileTests.java"
    text = tests.read_text("utf-8")
    # All static invalid fixtures may collide with an unknown exact candidate.
    start, end = text.index('for(String v:List.of('), text.index(')) {')
    fixtures = text[start:end]
    fixtures = fixtures.replace('"' + version + '"', '"0.0.0"')
    text = text[:start] + fixtures + text[end:]
    tests.write_text(text, encoding="utf-8")
    build = (source / "build.ps1").read_text("utf-8")
    build = build.replace("[ValidateSet('5.5.15','5.5.93')]", "[ValidateSet('" + version + "')]")
    # ABI marker is emitted by the real build script, not injected/guessed here.
    (target / "build.ps1").write_text(build, encoding="utf-8")
    return target


class CandidateBuildError(RuntimeError):
    def __init__(self, stage):
        self.stage = stage
        super().__init__("CI candidate build failed at " + stage)


def build_candidate(cache, output, version=None, executor=None):
    """Compile/test exact generated profile; return fresh Jar path and evidence."""
    c = compatibility()
    cache, output = Path(cache), Path(output)
    version = version or read_candidate(cache / "candidate.json", cache).version
    executor = executor or c.cli
    source_sha = c.test_bridge_helper().source_sha256()
    env = c.build_environment()
    toolchain = c.java_toolchain(executor=executor, env=env)
    with tempfile.TemporaryDirectory(prefix="ci-source-", dir=output) as directory:
        source = candidate_source_copy(directory, version)
        log = output / "build.log"
        log.write_text("", encoding="utf-8")  # this build owns/truncates its log
        try:
            executor(["pwsh", "-NoProfile", "-File", str(source / "build.ps1"), "-LpVersion", version,
                      "-LpCache", str(cache), "-OfficialLibs", str(cache / "libs")], cwd=source,
                     env=env, timeout=None, log=log)
        except RuntimeError as error:
            stage = "ABI" if "OBLP_CI_STAGE=ABI" in c.log_text(log) else "COMPILE"
            raise CandidateBuildError(stage) from error
        finally:
            for name in ('java-suites.json', 'test-results.txt', 'official-abi-refs.txt', 'production-javap.txt'):
                path = source / 'target' / ('lp-' + version) / name
                if path.is_file():
                    shutil.copyfile(path, output / name)
            c.safe_print(c.log_text(log))
        artifacts = source / "target" / ("lp-" + version)
        jar = artifacts / ("editor-bridge-1.0.0-lp-" + version + ".jar")
        fresh = output / jar.name
        shutil.copyfile(jar, fresh)
        for name in ("test-results.txt", "official-abi-refs.txt", "production-javap.txt", "java-suites.json"):
            shutil.copyfile(artifacts / name, output / name)
    if c.test_bridge_helper().source_sha256() != source_sha:
        raise ValueError("Candidate source changed during compilation")
    evidence = c.bridge_summary(fresh.read_bytes())
    evidence.update(toolchain=toolchain, profile="lp-" + version,
        source_policy="isolated allowlisted Java sources; latest 3-param constructor template; exact actual version guard; no fallback")
    manifest_path = cache / "candidate.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text("utf-8"))
        manifest["bridge_sha256"] = evidence["sha256"]
        manifest["bridge_size"] = fresh.stat().st_size
        manifest["source_sha256"] = source_sha
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return fresh, evidence


@dataclass(frozen=True)
class CandidateArtifacts:
    snapshot: CandidateSnapshot
    spec: object
    prepared: Path
    bridge: Path
    evidence: dict


def prepare_latest(cache, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    snapshot = discover_latest()
    prepared, spec, preparation = prepare_candidate(cache, snapshot)
    bridge, build = build_candidate(prepared, output, spec.version)
    return CandidateArtifacts(snapshot, spec, prepared, bridge, {"preparation": preparation, "build": build})


def validate_worker_candidate(path):
    root = compatibility().validate_worker_root()
    path = Path(path).absolute()
    expected = os.environ.get("OBLP_CI_CANDIDATE_SHA256", "")
    if (path != root / "candidate.json" or path.is_symlink() or not path.is_file()
            or path.stat().st_size > 65536 or len(expected) != 64
            or hashlib.sha256(path.read_bytes()).hexdigest() != expected):
        raise ValueError("Candidate requires parent-attested private worker manifest")
    return path


@contextmanager
def activate_candidate(manifest, prepared, fresh_bridge):
    """Worker-only context; restores all resolver/loader seams on exit, no production registry edit.

    Parent copies candidate.json into .ci-runtime-owner root and sets
    OBLP_CI_CANDIDATE_SHA256 to its SHA256 along with existing worker root/token.
    Bootstrap NoneBot before calling. Yields the actual production-class spec.
    """
    validate_worker_candidate(manifest)
    spec = read_candidate(manifest, prepared, live=True)
    from nonebot_plugin_onebot_luckperms.standalone import runtime
    from nonebot_plugin_onebot_luckperms.standalone.loader import LocalBridge
    from nonebot_plugin_onebot_luckperms.standalone import versions
    helper = compatibility().test_bridge_helper()
    path = helper.reject_links(fresh_bridge)
    manifest_data = upstream().object_json(Path(manifest).read_bytes())
    sha, size = manifest_data.get("bridge_sha256"), manifest_data.get("bridge_size")
    if (not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha)
            or type(size) is not int or not 0 < size <= 8 * 1024 * 1024
            or manifest_data.get("source_sha256") != helper.source_sha256()):
        raise ValueError("Fresh candidate Jar is not parent-attested build")
    if path.exists():
        raw = helper.bounded_bytes(path, 8 * 1024 * 1024)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError("Fresh candidate Jar does not match parent-attested build")
        helper.validate_jar(raw)
    approved_local = LocalBridge(path, sha, size)
    resolver, loader = runtime.resolve_version, runtime.ensure_bridge_resource
    version_resolver = versions.resolve_version
    bridge_picker = runtime.bridge_source
    # Only this marked CI exact candidate is approved here, never production pins.
    versions.resolve_version = lambda selected: spec if selected == spec.version else version_resolver(selected)
    runtime.resolve_version = lambda selected: spec if selected == spec.version else resolver(selected)
    # Production borrows the newest REVIEWED bridge for an unknown version and
    # marks the run degraded. A candidate must provision its own attested build:
    # the borrowed version (5.5.93 for 5.5.96) is rejected by the guard below,
    # and runtime.py treats that rejection as a degraded start - which left the
    # editor port with no listener at all while BEHAVIOR still demanded one.
    def bridge_source(selected):
        return (spec.version, False) if selected == spec.version else bridge_picker(selected)
    versions.bridge_source = runtime.bridge_source = bridge_source
    async def ensure_bridge_resource(selected, cache_dir, *, local=None):
        if selected != spec.version or local is not None and local != approved_local:
            raise ValueError("Candidate bridge requires exact attested version and receipt")
        return await loader(selected, cache_dir, local=approved_local)
    runtime.ensure_bridge_resource = ensure_bridge_resource
    try:
        yield spec
    finally:
        versions.resolve_version = version_resolver
        versions.bridge_source = runtime.bridge_source = bridge_picker
        runtime.resolve_version, runtime.ensure_bridge_resource = resolver, loader


async def candidate_health(client, version):
    """Use real authenticated client transport; exact CI-only candidate identity."""
    data = await client._request("GET", "/health")
    if (not isinstance(data, dict) or data.get("healthy") is not True or data.get("version") != "2"
            or data.get("mode") != "trust_realtime" or data.get("luckPermsVersion") != version
            or data.get("profile") != "lp-" + version):
        raise ValueError("Candidate bridge exact health mismatch")
    client._contract = ("2", "trust_realtime")
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=["latest"], default="latest")
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--phase", choices=compatibility().PHASES)
    args = parser.parse_args(argv)
    if args.phase:
        if args.prepare_only:
            raise ValueError('Phase CLI cannot combine prepare-only')
        return compatibility().phase_main(args)
    root_output = args.output.absolute()
    root_output.mkdir(parents=True, exist_ok=True)
    output = root_output / ("attempt-" + uuid4().hex)
    output.mkdir()
    report = {"attempt_directory": str(output), "channel": "latest", "status": "FAIL", "stage": "DISCOVERY",
              "stages": {stage: "NOT_RUN" for stage in STAGES}, "production_support_expanded": False}
    try:
        snapshot = discover_latest()
        report.update(version=snapshot.version, snapshot=asdict(snapshot))
        report["stages"]["DISCOVERY"] = "PASS"
        report["stage"] = "PREPARE"
        prepared, spec, report["preparation"] = prepare_candidate(args.cache.absolute(), snapshot)
        report["stages"]["PREPARE"] = "PASS"
        if not args.prepare_only:
            report["stage"] = "COMPILE"
            fresh, report["build"] = build_candidate(prepared, output, spec.version)
            report["stages"]["COMPILE"] = "PASS"
            report["stage"] = "ABI"
            # Same build flow ran exact ProfileTests and AbiLinkageTests; do not
            # infer ABI acceptance merely from a successfully packaged Jar.
            report['java_suites'] = compatibility().suite_summary(output)
            report["stages"]["ABI"] = "PASS"
            report["stage"] = "STARTUP"
            report["runtime"] = compatibility().run_runtime(spec.version, prepared, output, fresh,
                                                            candidate=prepared / "candidate.json")
            compatibility().require_runtime(report['runtime'], report['build']['sha256'])
            report['stages'].update(report['runtime']['stages'])
            report["stage"] = "CLEANUP"
            if report["runtime"]["tested_bridge"]["sha256"] != report["build"]["sha256"]:
                raise ValueError("Runtime did not test fresh candidate Jar")
        report['status'] = 'INCOMPLETE' if args.prepare_only else 'PASS'
        if not args.prepare_only and any(report['stages'][s] != 'PASS' for s in STAGES):
            raise ValueError('Required candidate stages did not all pass')
    except BaseException as error:
        report['status'] = 'FAIL'
        report["error_type"] = type(error).__name__
        if isinstance(error, CandidateBuildError) and error.stage == "ABI":
            report["stages"]["COMPILE"] = "PASS"
            report["stage"] = "ABI"
        report["stages"][report["stage"]] = "FAIL"
        runtime_path = output / "fresh-runtime.json"
        if runtime_path.exists():
            try:
                report["runtime"] = json.loads(runtime_path.read_text("utf-8"))
                report["stage"] = report["runtime"].get("stage", report["stage"])
                report["stages"].update(report["runtime"].get("stages", {}))
            except (OSError, ValueError) as evidence_error:
                report['runtime_evidence_error'] = type(evidence_error).__name__
    (output / "results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (root_output / "results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    compatibility().safe_print(compatibility().RESULT_PREFIX + json.dumps(report))
    return 0 if report['status'] in ('PASS', 'INCOMPLETE') else 1


if __name__ == "__main__":
    raise SystemExit(main())
