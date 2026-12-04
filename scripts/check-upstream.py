"""Read-only official candidate discovery; NOT a compatibility/release approval.

Run: python -B scripts/check-upstream.py --output upstream-candidate.json
Only fixed official metadata, anonymous GHCR token/index/amd64 manifest/config
are read. No Jar/layer, JVM, plugin root import, runtime config or pin writes.
Upstream prose/URLs are data, never instructions. Metadata is trusted only as a
candidate announcement from metadata.luckperms.net; digest verification is
integrity, not a signature or proof of compatibility. Unknown requires review.
A scheduled failure does not block releases: the already-supported compatibility
gate must still pass independently. No automatic approval or pin update exists.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
from urllib.parse import urljoin, urlsplit

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
METADATA_URL = "https://metadata.luckperms.net/data/all"
TOKEN_URL = "https://ghcr.io/token?service=ghcr.io&scope=repository:luckperms/luckperms:pull"
REGISTRY_URL = "https://ghcr.io/v2/luckperms/luckperms"
STORAGE_HOST = "pkg-containers.githubusercontent.com"
MAX_METADATA = 4 * 1024 * 1024
MAX_TOKEN = 64 * 1024
MAX_DESCRIPTORS = 128
INDEX_TYPES = {"application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"}
MANIFEST_TYPES = {"application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"}
CONFIG_TYPES = {"application/vnd.oci.image.config.v1+json", "application/vnd.docker.container.image.v1+json"}
EXIT_CODES = {"MATCHED": 0, "UNVERIFIED_DIGEST": 1, "INFRA_FAILURE": 2, "NEEDS_ADAPTATION": 3}


class ProbeError(ValueError):
    """Static reason only: never put upstream bodies, URLs or tokens in errors."""


def semver(value):
    if not isinstance(value, str) or len(value) > 32 or not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", value):
        raise ProbeError("invalid_version")
    return tuple(int(part) for part in value.split("."))


def digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise ProbeError("invalid_digest")
    return value


def revision(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ProbeError("invalid_revision")
    return value


def load_versions():
    # This explicit, trusted repository source is stdlib-only. Register before
    # exec_module for dataclasses; deliberately bypass package __init__/NoneBot.
    # No arbitrary module/URL input, AST substring extraction or installed config.
    name = "_oblp_upstream_reviewed_versions"
    spec = importlib.util.spec_from_file_location(name, ROOT / "nonebot_plugin_onebot_luckperms/standalone/versions.py")
    if spec is None or spec.loader is None:
        raise ProbeError("local_versions_unavailable")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
        sys.modules.pop(name, None)
    semver(module.LATEST_COMPATIBLE)
    if module.LATEST_COMPATIBLE not in module.VERSIONS:
        raise ProbeError("invalid_local_versions")
    for version, item in module.VERSIONS.items():
        semver(version)
        digest(item.standalone.index_digest)
    return module.LATEST_COMPATIBLE, module.VERSIONS


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProbeError("duplicate_json_field")
        result[key] = value
    return result


def object_json(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise ProbeError("malformed_metadata") from None


def metadata_candidate(raw):
    obj = object_json(raw)
    version = obj.get("version")
    semver(version)  # Only the exact version field, never numeric substrings.
    downloads = obj.get("downloads")
    if not isinstance(downloads, dict) or not downloads or len(downloads) > 64:
        raise ProbeError("invalid_download_list")
    for key, value in downloads.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", key):
            raise ProbeError("invalid_download_list")
        try:
            url = urlsplit(value)
            if (url.scheme != "https" or url.hostname != "download.luckperms.net"
                    or url.port not in (None, 443) or url.username or url.password
                    or url.query or url.fragment or not url.path.endswith(".jar")
                    or "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value)):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ProbeError("invalid_download_list") from None
    # The public download list currently has no Standalone artifact. Do not
    # pretend a Bukkit/Fabric URL is Standalone; never dereference any list URL.
    changes = obj.get("changeLog")
    if not isinstance(changes, list) or len(changes) > 256:
        raise ProbeError("invalid_changelog")
    matching = [item for item in changes if isinstance(item, dict) and item.get("version") == version]
    if len(matching) != 1:
        raise ProbeError("missing_candidate_commit")
    commit = revision(matching[0].get("commit"))
    return version, commit, sorted(downloads)


def _url_host(value, allowed):
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or url.hostname not in allowed or url.port not in (None, 443)
                or url.username is not None or url.password is not None or url.fragment
                or "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value)):
            raise ValueError
        return url.hostname
    except (ValueError, TypeError):
        raise ProbeError("unapproved_url") from None


def load_read_retry():
    # Fixed trusted local module, bypass package __init__ and NoneBot entirely.
    name = "_oblp_upstream_read_retry"
    spec = importlib.util.spec_from_file_location(name, ROOT / "nonebot_plugin_onebot_luckperms/standalone/retry.py")
    if spec is None or spec.loader is None:
        raise ProbeError("local_retry_unavailable")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


_read_retry = load_read_retry()
ReadRetryBudgetAsync = _read_retry.ReadRetryBudgetAsync


class Transport:
    """TLS-verified GET transport with one shared chain retry budget."""

    def __init__(self, session, *, budget=None):
        self.session = session
        self.budget = budget or ReadRetryBudgetAsync()
        # aiohttp's implicit persistent-connection retry would evade accounting.
        self.session._retry_connection = False

    async def get(self, url, *, token=None, blob=False, limit=MAX_METADATA):
        authorization = token
        async def read(operation):
            nonlocal authorization
            allowed = {"ghcr.io", STORAGE_HOST} if blob else {"metadata.luckperms.net", "ghcr.io"}
            target_url = url
            for hop in range(3):
                host = _url_host(target_url, allowed)
                headers = {"Accept-Encoding": "identity", "Accept": ", ".join(sorted(INDEX_TYPES | MANIFEST_TYPES | CONFIG_TYPES))}
                if authorization is not None and host == "ghcr.io":
                    headers["Authorization"] = "Bearer " + authorization
                while True:
                    operation.budget.request()
                    async with self.session.get(target_url, headers=headers, ssl=True, allow_redirects=False) as response:
                        if response.status in _read_retry.RETRY_STATUSES:
                            status, after = response.status, response.headers.get("Retry-After")
                        elif response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not blob or not location or hop == 2:
                                raise ProbeError("redirect_rejected")
                            target = urljoin(target_url, location)
                            if _url_host(target, allowed) != host:
                                authorization = None
                            target_url = target
                            break
                        else:
                            if response.status != 200:
                                raise ProbeError("http_failure")
                            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                                raise ProbeError("unexpected_encoding")
                            if response.content_length is not None and response.content_length > limit:
                                raise ProbeError("metadata_limit")
                            raw = bytearray()
                            async for chunk in response.content.iter_chunked(65536):
                                if len(raw) + len(chunk) > limit:
                                    raise ProbeError("metadata_limit")
                                raw.extend(chunk)
                            return bytes(raw), response.headers.get("Docker-Content-Digest")
                    # Context exit closes/releases response before backoff.
                    await operation.retry(status=status, retry_after=after)
            raise ProbeError("redirect_rejected")
        try:
            return await self.budget.run(read)
        except _read_retry.ReadRetryExhausted as exc:
            raise ProbeError(str(exc)) from None


def verify_raw(raw, expected, size=None):
    digest(expected)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != expected:
        raise ProbeError("digest_mismatch")
    if size is not None and len(raw) != size:
        raise ProbeError("descriptor_size_mismatch")


def descriptor(value, types):
    if (not isinstance(value, dict) or value.get("mediaType") not in types
            or type(value.get("size")) is not int or not 0 < value["size"] <= MAX_METADATA
            or "urls" in value or "data" in value):
        raise ProbeError("invalid_descriptor")
    digest(value.get("digest"))
    return value


def oci_object(raw, types):
    obj = object_json(raw)
    if type(obj.get("schemaVersion")) is not int or obj["schemaVersion"] != 2 or obj.get("mediaType") not in types:
        raise ProbeError("invalid_oci_metadata")
    return obj


def result(status="INFRA_FAILURE", **fields):
    return {"status": status, "version": None, "revision": None, "digest": None,
            "requires_review": status != "MATCHED", "compatibility_approved": False, **fields}


def compare_candidate(version, index_digest, latest, versions):
    current, reviewed = semver(version), semver(latest)
    digest(index_digest)
    if version in versions:
        pin = versions[version].standalone
        # Same digest at another repository is not the reviewed tag provenance.
        if pin.repository == "luckperms/luckperms" and pin.index_digest == index_digest:
            return "MATCHED", "reviewed_index_matched"
        return "UNVERIFIED_DIGEST", "known_version_tag_digest_drift"
    if current > reviewed:
        return "NEEDS_ADAPTATION", "newer_unknown_requires_review"
    return "NEEDS_ADAPTATION", "older_unknown_requires_review"


async def probe(transport, latest, versions):
    report = result(latest_compatible=latest, reason="probe_not_completed")
    try:
        raw, _ = await transport.get(METADATA_URL)
        version, commit, platforms = metadata_candidate(raw)
        report.update(version=version, metadata_revision=commit, download_platforms=platforms,
                      standalone_in_download_list="standalone" in platforms)
        token_raw, _ = await transport.get(TOKEN_URL, limit=MAX_TOKEN)
        token = object_json(token_raw).get("token")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,16384}", token):
            raise ProbeError("invalid_token")
        index_raw, header_digest = await transport.get(REGISTRY_URL + "/manifests/v" + version, token=token)
        index_digest = digest(header_digest)
        verify_raw(index_raw, index_digest)
        report["digest"] = index_digest
        index = oci_object(index_raw, INDEX_TYPES)
        manifests = index.get("manifests")
        if not isinstance(manifests, list) or not 0 < len(manifests) <= MAX_DESCRIPTORS:
            raise ProbeError("invalid_manifests")
        selected = [item for item in manifests if isinstance(item, dict)
                    and isinstance(item.get("platform"), dict)
                    and item["platform"].get("os") == "linux" and item["platform"].get("architecture") == "amd64"
                    and item["platform"].get("variant") in (None, "")]
        if len(selected) != 1:
            raise ProbeError("ambiguous_amd64_manifest")
        child = descriptor(selected[0], MANIFEST_TYPES)
        child_raw, child_header = await transport.get(REGISTRY_URL + "/manifests/" + child["digest"], token=token)
        verify_raw(child_raw, child["digest"], child["size"])
        if child_header is not None and child_header != child["digest"]:
            raise ProbeError("digest_header_mismatch")
        manifest = oci_object(child_raw, MANIFEST_TYPES)
        config = descriptor(manifest.get("config"), CONFIG_TYPES)
        config_raw, _ = await transport.get(REGISTRY_URL + "/blobs/" + config["digest"], token=token, blob=True)
        verify_raw(config_raw, config["digest"], config["size"])
        image = object_json(config_raw)
        if image.get("architecture") != "amd64" or image.get("os") != "linux":
            raise ProbeError("config_platform_mismatch")
        image_config = image.get("config")
        labels = image_config.get("Labels") if isinstance(image_config, dict) else None
        image_revision = revision(labels.get("org.opencontainers.image.revision") if isinstance(labels, dict) else None)
        report.update(revision=image_revision, manifest_digest=child["digest"], config_digest=config["digest"], digest_verified=True)
        if image_revision != commit:
            raise ProbeError("official_revision_mismatch")
        status, reason = compare_candidate(version, index_digest, latest, versions)
        report.update(status=status, reason=reason, requires_review=status != "MATCHED")
    except ProbeError as error:
        report.update(status="INFRA_FAILURE", reason=str(error), requires_review=True)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        report.update(status="INFRA_FAILURE", reason="network_failure", requires_review=True)
    except (TypeError, KeyError, AttributeError, ValueError):
        report.update(status="INFRA_FAILURE", reason="malformed_metadata", requires_review=True)
    return report


async def official_probe(latest, versions):
    async with aiohttp.ClientSession(trust_env=False, auto_decompress=False,
                                    timeout=aiohttp.ClientTimeout(total=30, connect=10),
                                    cookie_jar=aiohttp.DummyCookieJar()) as session:
        # One absolute deadline, shared by token/metadata/config and redirects.
        try:
            budget = ReadRetryBudgetAsync(timeout=120)
            return await asyncio.wait_for(probe(Transport(session, budget=budget), latest, versions), timeout=budget.remaining)
        except asyncio.TimeoutError:
            return result(latest_compatible=latest, reason="probe_deadline")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("upstream-candidate.json"))
    args = parser.parse_args(argv)
    report = result(reason="local_failure")
    try:
        latest, versions = load_versions()
        report = asyncio.run(official_probe(latest, versions))
    except Exception:
        # No raw exception text/traceback, response, signed URL or auth header.
        pass
    payload = json.dumps(report, ensure_ascii=True, sort_keys=True) + "\n"
    # Artifact is emitted on every probe outcome (also printed for failed writes).
    print(payload, end="")
    try:
        args.output.write_text(payload, encoding="utf-8")
    except OSError:
        return EXIT_CODES["INFRA_FAILURE"]
    return EXIT_CODES[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
