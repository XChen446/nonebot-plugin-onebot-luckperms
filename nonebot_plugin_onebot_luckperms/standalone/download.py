"""Pinned, anonymous GHCR artifact transport; never executes container contents.

Only the index, selected manifest and selected gzip layer are requested. All
three raw digests and the selected regular-file digest are independently checked.
Transient GET failures use shared request/attempt limits, with no total deadline.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
import re
import sys
import tempfile
import zlib
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp

from ..faults import Fault
from .retry import ReadRetryBudgetAsync, ReadRetryExhausted, RETRY_STATUSES, cleanup_call, report_failure

from .versions import (
    ArtifactPin, ALLOWED_BLOB_HOSTS, MAX_LAYER_BYTES, MAX_ARTIFACT_BYTES, MAX_TAR_BYTES,
)

_CHUNK = 64 * 1024
_MAX_METADATA = 4 * 1024 * 1024
# Faults that justify re-fetching through a configured mirror origin. Anything
# else (integrity, policy, protocol) is a verdict on the bytes themselves.
_MIRROR_FALLBACK_CATEGORIES = frozenset({"transport", "unavailable", "http"})
_MAX_COMPRESSED = MAX_LAYER_BYTES
_MAX_JAR = MAX_ARTIFACT_BYTES
_MAX_TAR = MAX_TAR_BYTES
_MAX_MEMBERS = 20000
# Exact reviewed hosts, never a suffix allowlist.
_BLOB_HOSTS = ALLOWED_BLOB_HOSTS - {"ghcr.io"}
_INDEX_TYPES = frozenset({"application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"})
_MANIFEST_TYPES = frozenset({"application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"})
_LAYER_TYPES = frozenset({"application/vnd.oci.image.layer.v1.tar+gzip", "application/vnd.docker.image.rootfs.diff.tar.gzip"})


class ArtifactError(RuntimeError):
    """Fail-closed provisioning error (remote bodies/tokens are never included)."""
    def __init__(self, message, *, fault=None):
        super().__init__(message)
        self.fault = fault if isinstance(fault, Fault) else Fault("integrity", "validate", "artifact")


def _path(name: str, *, directory: bool = False) -> str:
    if directory:
        name = name.rstrip("/")
    if (not name or len(name.encode("utf-8")) > 255 or name.startswith("/")
            or "\\" in name or ":" in name or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or any(p in ("", ".", "..") for p in name.split("/"))):
        raise ArtifactError("unsafe archive member path")
    return name


def validate_pin(pin: ArtifactPin) -> None:
    """Validate before resource acquisition; version resolution belongs to caller."""
    try:
        if not isinstance(pin, ArtifactPin) or pin.registry != "ghcr.io" or pin.repository not in {"luckperms/luckperms", "luckperms/rest-api"}:
            raise ArtifactError("unsupported artifact registry or repository")
        for value in (pin.index_digest, pin.manifest_digest, pin.layer_digest):
            if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
                raise ArtifactError("invalid pinned OCI digest")
        if not isinstance(pin.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", pin.sha256):
            raise ArtifactError("invalid pinned artifact hash")
        for size, ceiling in ((pin.compressed_size, _MAX_COMPRESSED), (pin.size, _MAX_JAR)):
            if type(size) is not int or not 0 < size <= ceiling:
                raise ArtifactError("invalid pinned artifact size")
        _path(pin.member)
    except (AttributeError, TypeError, UnicodeError):
        raise ArtifactError("invalid artifact pin") from None


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ArtifactError("duplicate metadata field")
        result[key] = value
    return result


def _object(raw: bytes) -> dict:
    try:
        obj = json.loads(raw, object_pairs_hook=_pairs,
                         parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(obj, dict) or obj.get("schemaVersion") != 2:
            raise ValueError
        return obj
    except (ValueError, UnicodeError, RecursionError):
        raise ArtifactError("invalid OCI metadata") from None


def _digest(raw: bytes, expected: str) -> None:
    if "sha256:" + hashlib.sha256(raw).hexdigest() != expected:
        raise ArtifactError("OCI metadata digest mismatch")


def _descriptor(items, digest: str, allowed: frozenset) -> dict:
    if not isinstance(items, list) or len(items) > _MAX_MEMBERS:
        raise ArtifactError("invalid OCI descriptors")
    selected = [item for item in items if isinstance(item, dict) and item.get("digest") == digest]
    if len(selected) != 1:
        raise ArtifactError("pinned OCI descriptor missing or duplicate")
    descriptor = selected[0]
    if (descriptor.get("mediaType") not in allowed or type(descriptor.get("size")) is not int
            or descriptor["size"] <= 0 or descriptor.get("urls")):
        raise ArtifactError("unsupported OCI descriptor")
    return descriptor


def _url(url: str, *, blob: bool, mirror_host: str | None = None) -> str:
    try:
        parsed = urlsplit(url)
        allowed = {"ghcr.io"} | (_BLOB_HOSTS if blob else set())
        if mirror_host:
            allowed = allowed | {mirror_host}
        if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.fragment
                or parsed.hostname not in allowed
                or any(ord(c) < 33 or ord(c) == 127 for c in url) or "\\" in url):
            raise ValueError
        return parsed.hostname
    except (ValueError, TypeError):
        raise ArtifactError("unapproved artifact URL") from None


async def _response(session, url, *, token=None, blob=False, operation=None, mirror_host=None):
    operation = operation or ReadRetryBudgetAsync().operation()
    # No automatic redirects: do not rely on library authorization stripping.
    authorization = None if operation.authorization_stripped else token
    for hop in range(4):
        host = _url(url, blob=blob, mirror_host=mirror_host)
        headers = {"Accept-Encoding": "identity", "Accept": ", ".join(sorted(_INDEX_TYPES | _MANIFEST_TYPES))}
        # Only the real registry gets the bearer token; a mirror never sees it.
        if authorization is not None and host == "ghcr.io":
            headers["Authorization"] = "Bearer " + authorization
        while True:
            operation.budget.request()
            response = await session.get(url, headers=headers, allow_redirects=False, ssl=True)
            if response.status not in RETRY_STATUSES:
                break
            status, after = response.status, response.headers.get("Retry-After")
            response.close()
            try:
                await operation.retry(status=status, retry_after=after)
            except ReadRetryExhausted as exc:
                raise ArtifactError(f"artifact HTTP status {status}; {exc}", fault=exc.fault) from None
        if response.status in (301, 302, 303, 307, 308):
            location = response.headers.get("Location")
            response.close()
            if not blob or not location or hop == 3:
                raise ArtifactError("artifact redirect rejected")
            target = urljoin(url, location)
            if _url(target, blob=True, mirror_host=mirror_host) != host:
                authorization = None  # Never restore after any host crossing.
                operation.authorization_stripped = True
            url = target
            continue
        if response.status != 200:
            status = response.status
            response.close()
            raise ArtifactError(f"artifact HTTP status {status}; no retry", fault=Fault("http", "download", "artifact", status=status, attempts=operation.attempts, requests=operation.budget.requests))
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            response.close()
            raise ArtifactError("unexpected HTTP content encoding")
        return response
    raise ArtifactError("artifact redirect limit")


async def _bytes(session, url, *, token=None, limit=_MAX_METADATA, budget=None, mirror_host=None):
    budget = budget or ReadRetryBudgetAsync()
    async def read(operation):
        response = await _response(session, url, token=token, operation=operation, mirror_host=mirror_host)
        try:
            if response.content_length is not None and response.content_length > limit:
                raise ArtifactError("metadata size limit exceeded")
            result = bytearray()
            async for chunk in response.content.iter_chunked(_CHUNK):
                if len(result) + len(chunk) > limit:
                    raise ArtifactError("metadata size limit exceeded")
                result.extend(chunk)
            return bytes(result)
        finally:
            response.close()
    return await budget.run(read)


async def _blob(session, url, pin, layer, *, token, budget, mirror_host=None):
    async def read(operation):
        response = await _response(session, url, token=token, blob=True, operation=operation, mirror_host=mirror_host)
        try:
            if response.content_length is not None and response.content_length != pin.compressed_size:
                raise ArtifactError("layer content size mismatch")
            count, digest = 0, hashlib.sha256()
            # Every full-body retry truncates the invocation-owned unique temp;
            # never append/resume or reuse the partial digest state.
            try:
                output = layer.open("wb")
            except OSError as exc:
                raise ArtifactError("artifact filesystem failure", fault=Fault("filesystem", "download", "artifact")) from None
            primary_error = None
            try:
                async for chunk in response.content.iter_chunked(_CHUNK):
                    count += len(chunk)
                    if count > pin.compressed_size:
                        raise ArtifactError("layer size limit exceeded")
                    try:
                        output.write(chunk)
                    except OSError as exc:
                        # Local writes must never become a transport retry.
                        raise ArtifactError("artifact filesystem failure", fault=Fault("filesystem", "download", "artifact")) from None
                    digest.update(chunk)
            except BaseException as exc:
                primary_error = exc
                raise
            finally:
                try:
                    output.close()
                except OSError as exc:
                    report_failure(exc, "cleanup", "artifact", "output")
                    if primary_error is None:
                        raise ArtifactError("artifact filesystem failure", fault=Fault("filesystem", "download", "artifact")) from None
            if count != pin.compressed_size or "sha256:" + digest.hexdigest() != pin.layer_digest:
                raise ArtifactError("layer digest or size mismatch")
        finally:
            response.close()
    await budget.run(read)


class _Tar:
    """Minimal streaming ustar reader: no PAX, GNU extensions, links or extraction."""
    def __init__(self, pin, output):
        self.pin, self.output = pin, output
        self.buffer = bytearray()
        self.remaining = self.padding = self.total = self.members = self.zeros = 0
        self.seen = set()
        self.selected = self.found = False
        self.hash = hashlib.sha256()

    @staticmethod
    def number(raw):
        if raw[0] & 128:
            raise ArtifactError("unsupported tar numeric encoding")
        value = raw.rstrip(b"\0 ").lstrip(b" ")
        if not value or any(c not in b"01234567" for c in value):
            raise ArtifactError("invalid tar number")
        return int(value, 8)

    @staticmethod
    def text(raw):
        prefix, _, suffix = raw.partition(b"\0")
        if any(suffix):
            raise ArtifactError("invalid tar string padding")
        try:
            return prefix.decode("utf-8", "strict")
        except UnicodeError:
            raise ArtifactError("invalid tar member encoding") from None

    def feed(self, data):
        self.total += len(data)
        if self.total > _MAX_TAR:
            raise ArtifactError("tar expansion limit exceeded")
        self.buffer.extend(data)
        while self.buffer:
            if self.remaining:
                count = min(self.remaining, len(self.buffer))
                part = self.buffer[:count]
                if self.selected:
                    self.output.write(part)
                    self.hash.update(part)
                del self.buffer[:count]
                self.remaining -= count
            elif self.padding:
                count = min(self.padding, len(self.buffer))
                if any(self.buffer[:count]):
                    raise ArtifactError("invalid tar data padding")
                del self.buffer[:count]
                self.padding -= count
            elif len(self.buffer) >= 512:
                header = bytes(self.buffer[:512])
                del self.buffer[:512]
                if not any(header):
                    self.zeros += 1
                    continue
                if self.zeros:
                    raise ArtifactError("tar data after end marker")
                self.members += 1
                if self.members > _MAX_MEMBERS:
                    raise ArtifactError("tar member limit exceeded")
                checksum = self.number(header[148:156])
                if checksum != sum(header[:148]) + 8 * 32 + sum(header[156:]):
                    raise ArtifactError("tar header checksum mismatch")
                kind = header[156:157]
                if kind not in (b"0", b"\0", b"5") or any(header[157:257]):
                    raise ArtifactError("unsupported tar member type or link")
                if header[257:263] not in (b"ustar\0", b"\0" * 6):
                    raise ArtifactError("unsupported tar header")
                name = self.text(header[:100])
                prefix = self.text(header[345:500])
                if prefix:
                    name = prefix + "/" + name
                name = _path(name, directory=kind == b"5")
                if name in self.seen:
                    raise ArtifactError("duplicate tar member")
                self.seen.add(name)
                size = self.number(header[124:136])
                if size > _MAX_TAR or (kind == b"5" and size):
                    raise ArtifactError("tar member size limit exceeded")
                self.selected = name == self.pin.member
                if self.selected:
                    if kind == b"5" or size != self.pin.size:
                        raise ArtifactError("pinned member type or size mismatch")
                    self.found = True
                self.remaining, self.padding = size, (-size) % 512
            else:
                break

    def finish(self):
        if (self.remaining or self.padding or self.buffer or self.zeros < 2 or not self.found
                or self.hash.hexdigest() != self.pin.sha256):
            raise ArtifactError("incomplete tar or artifact hash mismatch")


@contextmanager
def _safe_file(path, mode):
    file = path.open(mode)
    try:
        yield file
    finally:
        cleanup_call(file.close, primary=sys.exc_info()[1], resource="output")


async def _extract(layer, pin, destination):
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    with _safe_file(layer, "rb") as compressed, _safe_file(destination, "wb") as output:
        tar = _Tar(pin, output)
        try:
            while chunk := compressed.read(_CHUNK):
                pending = chunk
                while pending:
                    data = decoder.decompress(pending, _CHUNK)
                    pending = decoder.unconsumed_tail
                    tar.feed(data)
                    if decoder.unused_data:
                        raise ArtifactError("trailing or concatenated gzip stream")
                    await asyncio.sleep(0)
            if not decoder.eof:
                raise ArtifactError("incomplete gzip stream")
            tar.finish()
            output.flush()
            os.fsync(output.fileno())
        except zlib.error:
            raise ArtifactError("invalid gzip layer") from None


async def _attempt(session, pin, layer, budget, *, mirror_host: str | None):
    """One full fetch, from the official registry or through a mirror origin.

    A mirror is byte transport only. Every digest check below reads the local
    pin and never the response, so a hostile or broken mirror makes verification
    fail exactly the way bad official bytes would.
    """
    base_host = "ghcr.io" if mirror_host is None else mirror_host
    base = "https://" + base_host + "/v2/" + pin.repository
    raw = await _bytes(session, "https://" + base_host + "/token?service=" + base_host
                       + "&scope=repository:" + pin.repository + ":pull",
                       limit=64 * 1024, budget=budget, mirror_host=mirror_host)
    try:
        obj = json.loads(raw, object_pairs_hook=_pairs)
        anonymous = obj.get("token", obj.get("access_token"))
        if not isinstance(anonymous, str) or not anonymous or len(anonymous) > 16384 or any(ord(c) < 33 or ord(c) > 126 for c in anonymous):
            raise ValueError
    except (ValueError, AttributeError, UnicodeError):
        raise ArtifactError("invalid anonymous registry token") from None
    index_raw = await _bytes(session, base + "/manifests/" + pin.index_digest, token=anonymous, budget=budget, mirror_host=mirror_host)
    _digest(index_raw, pin.index_digest)
    index = _object(index_raw)
    if index.get("mediaType") not in _INDEX_TYPES:
        raise ArtifactError("unsupported pinned index")
    child = _descriptor(index.get("manifests"), pin.manifest_digest, _MANIFEST_TYPES)
    if child["size"] > _MAX_METADATA:
        raise ArtifactError("manifest size limit exceeded")
    manifest_raw = await _bytes(session, base + "/manifests/" + pin.manifest_digest, token=anonymous, limit=child["size"], budget=budget, mirror_host=mirror_host)
    if len(manifest_raw) != child["size"]:
        raise ArtifactError("manifest descriptor size mismatch")
    _digest(manifest_raw, pin.manifest_digest)
    manifest = _object(manifest_raw)
    if manifest.get("mediaType") != child["mediaType"]:
        raise ArtifactError("manifest media type mismatch")
    descriptor = _descriptor(manifest.get("layers"), pin.layer_digest, _LAYER_TYPES)
    if descriptor["size"] != pin.compressed_size:
        raise ArtifactError("layer descriptor size mismatch")
    await _blob(session, base + "/blobs/" + pin.layer_digest, pin, layer,
                token=anonymous, budget=budget, mirror_host=mirror_host)


async def _download(pin, destination, budget, mirror: str = ""):
    # Same-volume unique attempts, removed only by this invocation.
    layer_fd = jar_fd = -1
    layer = jar = None
    published = False
    try:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        layer_fd, layer_name = tempfile.mkstemp(prefix=".layer-", dir=destination.parent)
        layer = Path(layer_name)
        os.close(layer_fd)
        layer_fd = -1
        jar_fd, jar_name = tempfile.mkstemp(prefix=".jar-", dir=destination.parent)
        jar = Path(jar_name)
        os.close(jar_fd)
        jar_fd = -1
        async with aiohttp.ClientSession(auto_decompress=False, trust_env=False,
                                         timeout=aiohttp.ClientTimeout(total=None, connect=None,
                                                                       sock_connect=None, sock_read=None)) as session:
            session._retry_connection = False
            mirror_host = urlsplit(mirror).hostname if mirror else None
            # Official first, mirror second, but only for reachability faults.
            # A digest or policy failure means the bytes are wrong; re-fetching
            # them from a mirror would hide the real problem instead of fixing it.
            try:
                await _attempt(session, pin, layer, budget, mirror_host=None)
            except ArtifactError as official_error:
                if mirror_host is None or official_error.fault.category not in _MIRROR_FALLBACK_CATEGORIES:
                    raise
                if layer is None or not layer.exists():
                    raise
                await _attempt(session, pin, layer, budget, mirror_host=mirror_host)
            await _extract(layer, pin, jar)
            await asyncio.sleep(0)
            os.replace(jar, destination)
            published = True
    except ReadRetryExhausted as exc:
        raise ArtifactError(str(exc), fault=exc.fault) from None
    except (aiohttp.ClientError, OSError) as exc:
        raise ArtifactError("artifact transport or filesystem failure", fault=Fault("transport" if isinstance(exc, aiohttp.ClientError) else "filesystem", "download", "artifact")) from None
    finally:
        primary = sys.exc_info()[1]
        first = None
        actions = []
        if layer_fd != -1:
            actions.append(lambda: os.close(layer_fd))
        if jar_fd != -1:
            actions.append(lambda: os.close(jar_fd))
        if layer is not None:
            actions.append(lambda: layer.unlink(missing_ok=True))
        if jar is not None:
            actions.append(lambda: jar.unlink(missing_ok=True))
        for action in actions:
            try:
                cleanup_call(action, primary=primary or first, confirmed=published)
            except BaseException as error:
                first = error
        if first is not None:
            raise first


async def download_artifact(pin: ArtifactPin, destination: Path, *, mirror: str = "") -> Path:
    """Write a verified JAR atomically; preserve any previous destination on failure."""
    validate_pin(pin)
    destination = Path(destination)
    budget = ReadRetryBudgetAsync(timeout=None)
    await _download(pin, destination, budget, mirror)
    return destination
