"""Discover the newest official LuckPerms artifacts for the ``latest`` selector.

Reviewed versions keep their pins in ``versions.py``. ``latest`` deliberately
does not: the user who writes it is choosing the newest upstream release over
the compatibility guarantee, so this module resolves that release live.

Trust model is TOFU with a self-consistent digest chain, not a reviewed pin:
every OCI digest is verified against the bytes it describes, the amd64 child is
selected unambiguously, the image revision must match the metadata commit, and
the Standalone/REST members are still extracted through the same tar whitelist
the reviewed path uses. Nothing here decides that a release is *compatible* —
only that the bytes are the ones the official registry published.

Discovered pins are written to a snapshot under the plugin data directory so a
restart reuses them; discovery is network-bound and would otherwise gate every
boot. A snapshot is re-verified on load and never widens what is accepted.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import aiohttp

from .download import (
    _INDEX_TYPES,
    _LAYER_TYPES,
    _MANIFEST_TYPES,
    ArtifactError,
    _digest,
    _object,
    _pairs,
)
from .retry import RETRY_STATUSES, ReadRetryBudgetAsync
from .versions import ArtifactPin, VersionSpec

METADATA_URL = "https://metadata.luckperms.net/data/all"
REGISTRY_HOSTS = frozenset({"ghcr.io", "pkg-containers.githubusercontent.com"})
CONFIG_TYPES = frozenset({
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
})
STANDALONE_MEMBER = "opt/luckperms/luckperms-standalone.jar"
REST_MEMBER = "opt/luckperms/data/extensions/luckperms-rest-api-v1.jar"
SNAPSHOT_NAME = "discovered-latest.json"
_MAX_METADATA = 4 * 1024 * 1024
_MAX_TOKEN = 64 * 1024
_MAX_DESCRIPTORS = 128


class DiscoveryError(RuntimeError):
    """Discovery failed; never carries upstream bodies, URLs or tokens."""


def _json_object(raw: bytes) -> dict:
    """Parse a JSON object, rejecting duplicate keys and NaN/Infinity.

    ``_object`` requires OCI ``schemaVersion`` 2, which the metadata endpoint
    does not send, so upstream metadata needs its own parser with the same
    strictness on duplicates and non-standard constants. The duplicate-key hook
    raises ArtifactError, so it must be caught alongside the JSON errors.
    """
    try:
        obj = json.loads(raw, object_pairs_hook=_pairs,
                         parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, UnicodeError, RecursionError, ArtifactError):
        raise DiscoveryError("invalid JSON object") from None
    if not isinstance(obj, dict):
        raise DiscoveryError("invalid JSON object")
    return obj


def _semver(value):
    if not isinstance(value, str) or len(value) > 32 or not re.fullmatch(
            r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", value):
        raise DiscoveryError("invalid version")
    return value


def _revision(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise DiscoveryError("invalid revision")
    return value


def _oci_digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise DiscoveryError("invalid digest")
    return value


@dataclass(frozen=True)
class _Repository:
    repository: str
    member: str

    @property
    def token_url(self):
        return ("https://ghcr.io/token?service=ghcr.io&scope=repository:"
                + self.repository + ":pull")

    @property
    def registry_url(self):
        return "https://ghcr.io/v2/" + self.repository


_STANDALONE = _Repository("luckperms/luckperms", STANDALONE_MEMBER)
_REST = _Repository("luckperms/rest-api", REST_MEMBER)


async def _get(session, url, *, budget, token=None, blob=False, limit=_MAX_METADATA):
    """One verified GET. Redirects are followed only for blobs, and only to
    hosts this module trusts; the bearer token never crosses a host boundary."""
    authorization = token
    target = url

    async def read(operation):
        nonlocal authorization, target
        for hop in range(4):
            parsed_host = _host(target, blob=blob)
            headers = {"Accept-Encoding": "identity",
                       "Accept": ", ".join(sorted(_INDEX_TYPES | _MANIFEST_TYPES | CONFIG_TYPES))}
            if authorization is not None and parsed_host == "ghcr.io":
                headers["Authorization"] = "Bearer " + authorization
            while True:
                operation.budget.request()
                response = await session.get(target, headers=headers, ssl=True, allow_redirects=False)
                if response.status not in RETRY_STATUSES:
                    break
                status, after = response.status, response.headers.get("Retry-After")
                response.close()
                try:
                    await operation.retry(status=status, retry_after=after)
                except Exception as error:
                    raise DiscoveryError("metadata retry exhausted") from error
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                response.close()
                if not blob or not location or hop == 3:
                    raise DiscoveryError("redirect rejected")
                from urllib.parse import urljoin

                redirected = urljoin(target, location)
                if _host(redirected, blob=blob) != parsed_host:
                    authorization = None
                target = redirected
                continue
            if response.status != 200:
                response.close()
                raise DiscoveryError("metadata HTTP failure")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                response.close()
                raise DiscoveryError("unexpected content encoding")
            try:
                if response.content_length is not None and response.content_length > limit:
                    raise DiscoveryError("metadata size limit")
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    if len(raw) + len(chunk) > limit:
                        raise DiscoveryError("metadata size limit")
                    raw.extend(chunk)
                return bytes(raw)
            finally:
                response.close()
        raise DiscoveryError("redirect limit")

    return await budget.run(read)


def _host(url, *, blob):
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(url)
    except ValueError:
        raise DiscoveryError("unapproved URL") from None
    allowed = REGISTRY_HOSTS if blob else {"metadata.luckperms.net", "ghcr.io"}
    if (parsed.scheme != "https" or parsed.hostname not in allowed
            or parsed.username is not None or parsed.password is not None
            or parsed.port not in (None, 443) or parsed.fragment
            or any(ord(c) < 33 or ord(c) == 127 for c in url) or "\\" in url):
        raise DiscoveryError("unapproved URL")
    return parsed.hostname


async def _resolve_layer(session, budget, repo, token, index_digest, revision):
    """Walk index -> amd64 child -> config -> COPY layer, verifying every digest."""
    index_raw = await _get(session, repo.registry_url + "/manifests/" + index_digest, budget=budget, token=token)
    _digest(index_raw, index_digest)
    index = _object(index_raw)
    if index.get("mediaType") not in _INDEX_TYPES:
        raise DiscoveryError("unsupported index")
    manifests = index.get("manifests")
    if not isinstance(manifests, list) or not 0 < len(manifests) <= _MAX_DESCRIPTORS:
        raise DiscoveryError("invalid manifest list")
    selected = [item for item in manifests if isinstance(item, dict)
                and isinstance(item.get("platform"), dict)
                and item["platform"].get("os") == "linux"
                and item["platform"].get("architecture") == "amd64"
                and item["platform"].get("variant") in (None, "")]
    if len(selected) != 1:
        raise DiscoveryError("ambiguous amd64 manifest")
    child = selected[0]
    if child.get("mediaType") not in _MANIFEST_TYPES:
        raise DiscoveryError("unsupported manifest")
    manifest_digest = _oci_digest(child.get("digest"))
    manifest_raw = await _get(session, repo.registry_url + "/manifests/" + manifest_digest,
                              budget=budget, token=token, limit=child.get("size", _MAX_METADATA))
    if child.get("size") is not None and len(manifest_raw) != child["size"]:
        raise DiscoveryError("manifest size mismatch")
    _digest(manifest_raw, manifest_digest)
    manifest = _object(manifest_raw)
    config = manifest.get("config")
    if (not isinstance(config, dict) or config.get("mediaType") not in CONFIG_TYPES
            or type(config.get("size")) is not int or config["size"] <= 0
            or config.get("urls")):
        raise DiscoveryError("unsupported config descriptor")
    config_digest = _oci_digest(config.get("digest"))
    config_raw = await _get(session, repo.registry_url + "/blobs/" + config_digest,
                            budget=budget, token=token, blob=True, limit=config["size"])
    _digest(config_raw, config_digest)
    # An image config blob carries no OCI schemaVersion, so it needs the plain
    # strict JSON parser rather than the OCI one.
    image = _json_object(config_raw)
    if image.get("architecture") != "amd64" or image.get("os") != "linux":
        raise DiscoveryError("config platform mismatch")
    labels = image.get("config", {}).get("Labels") if isinstance(image.get("config"), dict) else None
    image_revision = _revision(labels.get("org.opencontainers.image.revision") if isinstance(labels, dict) else None)
    if revision is not None and image_revision != revision:
        raise DiscoveryError("official revision mismatch")
    layer = _copy_layer(manifest, image, Path(repo.member).name)
    return manifest_digest, layer


def _copy_layer(manifest, image, jar_name):
    """Map non-empty OCI history to layers; never guess a layer number."""
    layers, history = manifest.get("layers"), image.get("history")
    if not isinstance(layers, list) or not isinstance(history, list):
        raise DiscoveryError("missing layers or history")
    real = [item for item in history if isinstance(item, dict) and not item.get("empty_layer", False)]
    diff_ids = image.get("rootfs", {}).get("diff_ids", [])
    if len(real) != len(layers) or len(diff_ids) != len(layers):
        raise DiscoveryError("layer/history mismatch")
    # Exactly one COPY produced this Jar; matching on its own name keeps the two
    # repositories from ever selecting each other's layer.
    matches = [i for i, item in enumerate(real)
               if str(item.get("created_by", "")).startswith("COPY ")
               and jar_name in str(item.get("created_by", ""))]
    if len(matches) != 1:
        raise DiscoveryError("ambiguous COPY layer")
    layer = layers[matches[0]]
    if (not isinstance(layer, dict) or layer.get("mediaType") not in _LAYER_TYPES
            or type(layer.get("size")) is not int or layer["size"] <= 0
            or "urls" in layer or "data" in layer):
        raise DiscoveryError("invalid COPY layer")
    _oci_digest(layer.get("digest"))
    return layer


async def _jar_identity(session, budget, repo, token, layer, member):
    """Hash the exact tar member so the pin can carry a Jar sha256 and size."""
    compressed = await _get(session, repo.registry_url + "/blobs/" + layer["digest"],
                            budget=budget, token=token, blob=True, limit=layer["size"])
    _digest(compressed, layer["digest"])
    digest = hashlib.sha256()
    size = 0
    found = False
    import gzip
    import tarfile
    import io

    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for entry in tar:
                if entry.name != member:
                    continue
                if not entry.isfile() or entry.size <= 0:
                    raise DiscoveryError("member is not a regular file")
                extracted = tar.extractfile(entry)
                if extracted is None:
                    raise DiscoveryError("member unreadable")
                while True:
                    chunk = extracted.read(65536)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                found = True
                break
    if not found or size <= 0:
        raise DiscoveryError("member missing from layer")
    return digest.hexdigest(), size


async def discover(*, mirror: str = "") -> VersionSpec:
    """Resolve the newest upstream release into a complete VersionSpec."""
    try:
        return await _discover(mirror=mirror)
    except DiscoveryError:
        raise
    except ArtifactError as error:
        # The shared digest/OCI helpers raise ArtifactError; callers of this
        # module only handle DiscoveryError, so translate rather than leak.
        raise DiscoveryError("artifact verification failed") from None
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
        raise DiscoveryError("discovery transport failure") from None


async def _discover(*, mirror: str = "") -> VersionSpec:
    budget = ReadRetryBudgetAsync(timeout=None)
    timeout = aiohttp.ClientTimeout(total=None, connect=None, sock_connect=None, sock_read=None)
    async with aiohttp.ClientSession(auto_decompress=False, trust_env=False, timeout=timeout,
                                     cookie_jar=aiohttp.DummyCookieJar()) as session:
        session._retry_connection = False
        metadata = _json_object(await _get(session, METADATA_URL, budget=budget))
        version = _semver(metadata.get("version"))
        changes = metadata.get("changeLog")
        if not isinstance(changes, list) or len(changes) > 256:
            raise DiscoveryError("invalid changelog")
        matching = [item for item in changes
                    if isinstance(item, dict) and item.get("version") == version]
        if len(matching) != 1:
            raise DiscoveryError("missing candidate commit")
        revision = _revision(matching[0].get("commit"))

        pins = {}
        for repo in (_STANDALONE, _REST):
            token_raw = await _get(session, repo.token_url, budget=budget, limit=_MAX_TOKEN)
            token = _json_object(token_raw).get("token")
            if not isinstance(token, str) or not token or len(token) > 16384:
                raise DiscoveryError("invalid registry token")
            # Standalone is published per version; the REST extension is not — its
            # registry carries only rolling `latest`/`main` tags and no version tag
            # at all, so "newest" there means that tag.
            tag = "v" + version if repo is _STANDALONE else "latest"
            tag_raw = await _get(session, repo.registry_url + "/manifests/" + tag,
                                 budget=budget, token=token)
            # The tag response's own digest is authoritative for what was served;
            # re-verify by fetching that digest rather than trusting the tag bytes.
            index_digest = "sha256:" + hashlib.sha256(tag_raw).hexdigest()
            # Only Standalone is tied to the metadata commit. The REST extension
            # rolls independently, so its revision is checked for shape only.
            expected_revision = revision if repo is _STANDALONE else None
            manifest_digest, layer = await _resolve_layer(session, budget, repo, token,
                                                          index_digest, expected_revision)
            sha256, size = await _jar_identity(session, budget, repo, token, layer, repo.member)
            pins[repo.member] = ArtifactPin(
                registry="ghcr.io", repository=repo.repository,
                index_digest=index_digest, manifest_digest=manifest_digest,
                layer_digest=layer["digest"], compressed_size=layer["size"],
                member=repo.member, sha256=sha256, size=size)
        return VersionSpec(version, pins[STANDALONE_MEMBER], pins[REST_MEMBER])


def snapshot_path(data_dir) -> Path:
    return Path(data_dir) / SNAPSHOT_NAME


def save_snapshot(data_dir, spec: VersionSpec) -> None:
    """Persist a discovered spec so a later start does not need the network."""
    target = snapshot_path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".discovered-", dir=target.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        temporary.write_text(json.dumps(asdict(spec), indent=2), encoding="utf-8")
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def load_snapshot(data_dir) -> VersionSpec | None:
    """Rebuild a discovered spec; ArtifactPin revalidates every field."""
    target = snapshot_path(data_dir)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        standalone, rest = raw["standalone"], raw["rest"]
        if not isinstance(standalone, dict) or not isinstance(rest, dict):
            return None
        return VersionSpec(_semver(raw["version"]), ArtifactPin(**standalone), ArtifactPin(**rest))
    except (KeyError, TypeError, ValueError):
        return None


def is_latest(value) -> bool:
    return value == "latest"


async def resolve_latest_async(data_dir, *, mirror: str = "") -> VersionSpec:
    """Snapshot first, then a live discovery; never silently falls back.

    A cached snapshot keeps a restart offline-capable. Discovery runs only when
    no snapshot exists. A failed discovery is an error, not a quiet downgrade to
    the reviewed default: the user asked for the newest release, so silently
    serving an older one would defeat the point of writing ``latest``.
    """
    cached = load_snapshot(data_dir)
    if cached is not None:
        return cached
    spec = await discover(mirror=mirror)
    save_snapshot(data_dir, spec)
    return spec
