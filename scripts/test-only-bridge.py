"""Test-script-only source bridge attestation. Never imported by production.

Metadata is a local CI build receipt, NOT a trusted GitHub Release digest. Only
explicit script CLI approval or an already marked parent may transfer it.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = ("5.5.15", "5.5.93")
ENV_KEYS = ("OBLP_TEST_BRIDGE_ASSET_ROOT", "OBLP_TEST_BRIDGE_MANIFEST_SHA256",
            "OBLP_TEST_BRIDGE_SOURCE_SHA256")
MAX_JAR = 8 * 1024 * 1024


def reject_links(path):
    path = Path(path).absolute()
    if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)()
           for p in (path, *path.parents)):
        raise ValueError("Test bridge paths must not traverse links")
    return path


def bounded_bytes(path, limit):
    path = reject_links(path)
    if not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError("Missing bounded regular test bridge input")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if not 0 < len(raw) <= limit:
        raise ValueError("Test bridge input exceeded bound")
    return raw


def source_sha256():
    """Working-tree content fingerprint, not a tag, commit claim or Git call."""
    java = reject_links(ROOT / "java-editor-bridge/src")
    entries = list(java.rglob("*"))
    for entry in entries:
        reject_links(entry)
    paths = sorted((p for p in entries if p.is_file()),
                   key=lambda p: p.relative_to(ROOT).as_posix())
    if not paths:
        raise ValueError("Missing reviewed bridge sources")
    paths += [ROOT / "java-editor-bridge/build.ps1",
              ROOT / "nonebot_plugin_onebot_luckperms/standalone/versions.py"]
    records = {p.relative_to(ROOT).as_posix(): hashlib.sha256(bounded_bytes(p, MAX_JAR)).hexdigest()
               for p in paths}
    return hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate test bridge metadata field")
        result[key] = value
    return result


def validate_build(path, *, manifest_sha=None, source_sha=None, require_assets=True):
    path = reject_links(path)
    if path.name != "bridge-build.json":
        raise ValueError("Expected explicit bridge-build.json")
    raw = bounded_bytes(path, 65536)
    sha = hashlib.sha256(raw).hexdigest()
    if manifest_sha is not None and sha != manifest_sha:
        raise ValueError("Parent test bridge manifest changed")
    obj = json.loads(raw, object_pairs_hook=pairs)
    if (not isinstance(obj, dict) or set(obj) not in ({"schema", "source_sha256", "profiles"}, {"schema", "source_sha256", "source_sha", "profiles"})
            or type(obj["schema"]) is not int or obj["schema"] != 1
            or not isinstance(obj["profiles"], dict) or set(obj["profiles"]) != set(VERSIONS)):
        raise ValueError("Test bridge receipt requires exact two reviewed profiles")
    if "source_sha" in obj and (not isinstance(obj["source_sha"], str) or not re.fullmatch(r"[0-9a-f]{40}", obj["source_sha"])):
        raise ValueError("Invalid verified source commit")
    current = source_sha256()
    if obj["source_sha256"] != current or source_sha is not None and current != source_sha:
        raise ValueError("Test bridge source fingerprint changed")
    for version in VERSIONS:
        item = obj["profiles"][version]
        if (not isinstance(item, dict) or set(item) != {"file", "sha256", "size"}
                or item["file"] != "editor-bridge-lp-" + version + ".jar"
                or not isinstance(item["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
                or type(item["size"]) is not int or not 0 < item["size"] <= MAX_JAR):
            raise ValueError("Invalid exact test bridge profile metadata")
        asset = reject_links(path.parent / item["file"])
        if not require_assets and not asset.exists():
            continue
        content = bounded_bytes(asset, MAX_JAR)
        if len(content) != item["size"] or hashlib.sha256(content).hexdigest() != item["sha256"]:
            raise ValueError("Test bridge bytes do not match build receipt")
        validate_jar(content)
    return obj, sha


def validate_jar(raw):
    # Load only the reviewed validator source, without initializing NoneBot.
    name = "_oblp_test_bridge_validator"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "nonebot_plugin_onebot_luckperms/standalone/loader.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    sys.modules[name]._validate_jar(raw)


def environment(path):
    path = reject_links(path)
    if not path.exists():
        return {}  # Explicit missing receipt means normal production download, not ENV adoption.
    obj, sha = validate_build(path, require_assets=False)
    return dict(zip(ENV_KEYS, (str(path.parent), sha, obj["source_sha256"])))


def marked_parent(env):
    """Only forward a receipt from a private test parent; never adopt app ENV."""
    root, token = env.get("OBLP_MANAGED_WORKER_ROOT"), env.get("OBLP_MANAGED_WORKER_TOKEN", "")
    if not root or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Test bridge forwarding requires marked parent")
    directory = reject_links(root)
    if directory != Path.cwd().resolve():
        raise ValueError("Test bridge forwarding requires current private parent")
    if bounded_bytes(directory / ".managed-test-owner", 32).decode("ascii") != token:
        raise ValueError("Test bridge forwarding parent marker mismatch")


def forwarded_environment(env):
    if not any(key in env for key in ENV_KEYS):
        return {}
    marked_parent(env)
    if not all(env.get(key) for key in ENV_KEYS):
        raise ValueError("Incomplete parent test bridge receipt")
    # No asset IO in forwarding: unknown-version workers must reject before it.
    return {key: env[key] for key in ENV_KEYS}


@contextmanager
def activate(version, env=None):
    """Call ONLY after the script's private worker root/token has been checked."""
    if version not in VERSIONS:
        raise ValueError("Unsupported LuckPerms version for test bridge")
    env = os.environ if env is None else env
    if not any(key in env for key in ENV_KEYS):
        yield  # Default local opt-in still uses real production Release downloads.
        return
    if not all(env.get(key) for key in ENV_KEYS):
        raise ValueError("Incomplete parent test bridge receipt")
    if env.get("OBLP_MANAGED_WORKER_ROOT"):
        marked_parent(env)
    else:
        directory = reject_links(Path.cwd())
        token = env.get("OBLP_STRESS_WORKER_TOKEN", "")
        if (not re.fullmatch(r"[0-9a-f]{32}", token) or directory.parent.name != "oblp-stress"
                or not directory.name.startswith("oblp-stress-")
                or bounded_bytes(directory / ".oblp-stress-worker", 32).decode("ascii") != token):
            raise ValueError("Test bridge activation requires marked private worker")
    path = Path(env[ENV_KEYS[0]]) / "bridge-build.json"
    obj, _ = validate_build(path, manifest_sha=env[ENV_KEYS[1]], source_sha=env[ENV_KEYS[2]], require_assets=False)
    from nonebot_plugin_onebot_luckperms.standalone import runtime
    from nonebot_plugin_onebot_luckperms.standalone.loader import LocalBridge
    item = obj["profiles"][version]
    approved_local = LocalBridge(path.parent / item["file"], item["sha256"], item["size"])
    loader = runtime.ensure_bridge_resource
    async def ensure_bridge_resource(selected, cache_dir, *, local=None):
        if selected != version or local is not None and local != approved_local:
            raise ValueError("Test bridge requires exact reviewed version and receipt")
        return await loader(selected, cache_dir, local=approved_local)
    runtime.ensure_bridge_resource = ensure_bridge_resource
    try:
        yield approved_local
    finally:
        runtime.ensure_bridge_resource = loader
