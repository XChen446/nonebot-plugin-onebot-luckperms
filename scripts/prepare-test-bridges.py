"""Prepare two source-built test bridges; no package resources or release claim.

Official inputs are copied from pinned stopped images when no explicit prepared
cache is supplied. This command owns fresh compilation; it never attests an old
target by hashing it alongside current source. No managed runtime/public acceptance here.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    obj = importlib.util.module_from_spec(spec)
    sys.modules[name] = obj
    spec.loader.exec_module(obj)
    return obj


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-root", type=Path, default=ROOT / "java-editor-bridge/target/test-cache")
    parser.add_argument("--old-cache", type=Path)
    parser.add_argument("--latest-cache", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "java-editor-bridge/target/release-assets")
    parser.add_argument("--source-sha", help="Verified checkout commit supplied by the workflow; no Git invocation")
    args = parser.parse_args(argv)
    if args.source_sha and not re.fullmatch(r"[0-9a-f]{40}", args.source_sha):
        raise ValueError("Expected verified 40-character source commit")
    c, h = module("_prepare_test_compatibility", "ci-compatibility.py"), module("_prepare_test_receipt", "test-only-bridge.py")
    output = h.reject_links(args.output)
    # Never write a generated artifact or hash metadata into the import package.
    if output.is_relative_to(ROOT / "nonebot_plugin_onebot_luckperms"):
        raise ValueError("Bridge output must stay outside the package")
    allowed = {"bridge-build.json", *("editor-bridge-lp-" + v + ".jar" for v in h.VERSIONS)}
    if output.exists() and (not output.is_dir() or any(p.name not in allowed for p in output.iterdir())):
        raise ValueError("Bridge output contains unrelated files; use a dedicated output directory")
    source = h.source_sha256()
    output.parent.mkdir(parents=True, exist_ok=True)
    profiles = {}
    with tempfile.TemporaryDirectory(prefix="bridge-build-", dir=output.parent) as name:
        stage = Path(name)
        for version, provided in zip(h.VERSIONS, (args.old_cache, args.latest_cache)):
            if h.source_sha256() != source:
                raise ValueError("Bridge source changed before compilation")
            if provided is None:
                prepared, _ = c.prepare(version, args.cache_root.absolute())
            else:
                prepared = h.reject_links(provided)
                spec = c.versions_module().resolve_version(version)
                for pin, filename in ((spec.standalone, "luckperms-standalone.jar"), (spec.rest, "luckperms-rest-api-v1.jar")):
                    c.verify_pin(prepared / filename, pin)
                c.library_hashes(prepared / "libs")
            evidence_dir = stage / ("lp-" + version)
            evidence_dir.mkdir()
            evidence = c.build(version, prepared, evidence_dir)
            c.suite_summary(evidence_dir)
            if h.source_sha256() != source:
                raise ValueError("Bridge source changed during compilation")
            jar = evidence_dir / ("editor-bridge-1.0.0-lp-" + version + ".jar")
            raw = h.bounded_bytes(jar, h.MAX_JAR)
            h.validate_jar(raw)
            sha = hashlib.sha256(raw).hexdigest()
            if sha != evidence["sha256"]:
                raise ValueError("Fresh checked build output changed")
            filename = "editor-bridge-lp-" + version + ".jar"
            (stage / filename).write_bytes(raw)
            profiles[version] = dict(file=filename, sha256=sha, size=len(raw))
        receipt = dict(schema=1, source_sha256=source, profiles=profiles)
        if args.source_sha:
            receipt["source_sha"] = args.source_sha
        (stage / "bridge-build.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        h.validate_build(stage / "bridge-build.json")
        # Publish manifest last; interrupted transfer cannot attest partial bytes.
        output.mkdir(parents=True, exist_ok=True)
        for item in profiles.values():
            destination = h.reject_links(output / item["file"])
            shutil.copyfile(stage / item["file"], destination)
        shutil.copyfile(stage / "bridge-build.json", h.reject_links(output / "bridge-build.json"))
    print("Prepared exact two checked source bridges: " + str(output / "bridge-build.json"))
    print("Local CI build receipt only; not embedded package resources or published Release proof.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
