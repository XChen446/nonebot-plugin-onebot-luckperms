"""Fetch plugin-owned bridges from the installed package's stable GitHub Release.

Trust the fixed GitHub HTTPS API's asset digest, not wheel metadata or a cache
sidecar. GitHub/repository maintainers can replace releases: this is an online
GitHub authority, not an independently signed or package-pinned artifact.
No embedded bridge or official LuckPerms engine is read as a fallback.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
from importlib import metadata
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urljoin, urlsplit
import zipfile

_REPO = "XChen446/nonebot-plugin-onebot-luckperms"
_API = "https://api.github.com/repos/" + _REPO
_MAX_METADATA = 1024 * 1024
_MAX_JAR = 8 * 1024 * 1024
_ASSET_HOSTS = frozenset({"github.com", "release-assets.githubusercontent.com",
                          "objects.githubusercontent.com"})


class BridgeResourceError(RuntimeError):
    """Invalid release bridge; never includes response bodies or signed URLs."""


@dataclass(frozen=True)
class BridgeResource:
    filename: str
    sha256: str
    content: bytes


@dataclass(frozen=True)
class LocalBridge:
    """Explicit source-built bridge descriptor, never an environment override."""
    path: Path
    sha256: str
    size: int


def _local_descriptor(local, filename):
    if local is not None and (not isinstance(local, LocalBridge)
            or not isinstance(local.path, Path) or local.path.name not in {
                filename, filename.replace("editor-bridge-lp-", "editor-bridge-1.0.0-lp-")}
            or not isinstance(local.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", local.sha256)
            or type(local.size) is not int or not 0 < local.size <= _MAX_JAR):
        raise BridgeResourceError("Local bridge descriptor is invalid")


def _github_token():
    # Read exactly this variable once per remote invocation. Never consult
    # aliases, proxy/netrc/cookie state or include rejected values in errors.
    token = os.environ.get("GH_TOKEN")
    if token is None or token == "":
        return None
    if (not isinstance(token, str) or len(token) > 8192
            or not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token)):
        raise BridgeResourceError("GitHub API credential is invalid")
    return token


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _validate_jar(raw: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as jar:
            entries = jar.infolist()
            names = [entry.filename for entry in entries]
            if len(entries) > 2000 or len(names) != len(set(names)):
                raise ValueError
            required = {
                "extension.json",
                "org/oblp/editorbridge/EditorBridgeExtension.class",
                "org/oblp/editorbridge/LpProfile.class",
                "org/oblp/editorbridge/BridgeServer.class",
            }
            if not required.issubset(names) or sum(e.file_size for e in entries) > 32 * 1024 * 1024:
                raise ValueError
            for entry in entries:
                name = entry.filename.rstrip("/")
                mode = entry.external_attr >> 16
                if (not name or name.startswith("/") or "\\" in name or ":" in name
                        or any(p in ("", ".", "..") for p in name.split("/"))
                        or any(ord(c) < 32 for c in name)
                        or stat.S_ISLNK(mode) or entry.flag_bits & 1
                        or name.startswith(("me/lucko/", "net/luckperms/"))
                        or name.lower().endswith((".jar", ".jarinjar"))):
                    raise ValueError
            if jar.testzip() is not None:
                raise ValueError
            descriptor = jar.read("extension.json")
            if len(descriptor) > 4096 or json.loads(descriptor, object_pairs_hook=_pairs) != {
                "class": "org.oblp.editorbridge.EditorBridgeExtension"
            }:
                raise ValueError
    except (ValueError, OSError, zipfile.BadZipFile, RuntimeError, UnicodeError, NotImplementedError, RecursionError):
        raise BridgeResourceError("Release bridge JAR is invalid or contains LuckPerms") from None


def release_tag() -> str:
    """Use only canonical stable installed distribution versions >= 0.2.0."""
    try:
        version = metadata.version("nonebot-plugin-onebot-luckperms")
        if (not isinstance(version, str) or len(version) > 64
                or not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version)
                or tuple(map(int, version.split("."))) < (0, 2, 0)):
            raise ValueError
        return "v" + version
    except (metadata.PackageNotFoundError, ValueError, TypeError):
        raise BridgeResourceError("Installed package has no supported stable release version") from None


def _asset(raw, tag, filename):
    try:
        obj = json.loads(raw, object_pairs_hook=_pairs,
                         parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if (not isinstance(obj, dict) or obj.get("tag_name") != tag
                or obj.get("draft") is not False or obj.get("prerelease") is not False):
            raise ValueError
        assets = obj["assets"]
        if not isinstance(assets, list) or len(assets) > 128 or any(not isinstance(a, dict) for a in assets):
            raise ValueError
        matches = [a for a in assets if a.get("name") == filename]
        if len(matches) != 1:
            raise ValueError
        asset = matches[0]
        digest, size, asset_id = asset["digest"], asset["size"], asset["id"]
        url = "https://github.com/" + _REPO + "/releases/download/" + tag + "/" + filename
        if (asset.get("state") != "uploaded" or type(size) is not int or not 0 < size <= _MAX_JAR
                or not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                or type(asset_id) is not int or asset_id <= 0
                or asset.get("url") != _API + "/releases/assets/" + str(asset_id)
                or asset.get("browser_download_url") != url):
            raise ValueError
        return digest[7:], size, url
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        raise BridgeResourceError("Release metadata or required asset digest is invalid") from None


def _url(url, *, asset):
    try:
        if not isinstance(url, str) or any(ord(c) < 33 or ord(c) == 127 for c in url) or "\\" in url:
            raise ValueError
        parsed = urlsplit(url)
        hosts = _ASSET_HOSTS if asset else {"api.github.com"}
        if (parsed.scheme != "https" or parsed.netloc not in hosts or parsed.username is not None
                or parsed.password is not None or parsed.port is not None or "#" in url):
            raise ValueError
        return url
    except (TypeError, ValueError):
        raise BridgeResourceError("Unapproved bridge download URL") from None


async def _response(session, initial_url, operation, *, asset, token=None):
    from .retry import RETRY_STATUSES
    url = initial_url
    if not asset and not re.fullmatch(re.escape(_API) + r"/releases/tags/v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", url):
        raise BridgeResourceError("Unapproved bridge API path")
    for hop in range(4):
        _url(url, asset=asset)
        headers = {"Accept-Encoding": "identity",
                   "Accept": "application/octet-stream" if asset else "application/vnd.github+json"}
        if not asset and token is not None:
            headers["Authorization"] = "Bearer " + token
        while True:
            operation.budget.request()
            response = await session.get(url, headers=headers, allow_redirects=False, ssl=True)
            # This opt-in 403 policy is only for loader GETs, never generic writes.
            if response.status not in RETRY_STATUSES and response.status != 403:
                break
            status, after = response.status, response.headers.get("Retry-After")
            response.close()
            await operation.retry(status=status, retry_after=after)
        if response.status in (301, 302, 303, 307, 308):
            location = response.headers.get("Location")
            response.close()
            if not asset or hop == 3 or not location:
                raise BridgeResourceError("Bridge redirect rejected")
            # Validate before urljoin, which would otherwise strip control bytes.
            _url(location, asset=True)
            url = urljoin(url, location)
            continue
        if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
            response.close()
            raise BridgeResourceError("Bridge HTTP response rejected")
        return response
    raise BridgeResourceError("Bridge redirect limit exceeded")


async def _read(session, url, operation, *, limit, output=None, token=None):
    from .retry import retryable_transport
    while True:
        try:
            response = await _response(session, url, operation, asset=output is not None, token=token)
            try:
                if response.content_length is not None and (response.content_length > limit
                        or output is not None and response.content_length != limit):
                    raise BridgeResourceError("Bridge response size mismatch")
                raw = bytearray()
                # The invocation owns this exclusive temp; body retries truncate it.
                if output is not None:
                    output.seek(0)
                    output.truncate()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(raw) + len(chunk) > limit:
                        raise BridgeResourceError("Bridge response exceeds size limit")
                    raw.extend(chunk)
                    if output is not None:
                        output.write(chunk)
                return bytes(raw)
            finally:
                response.close()
        except Exception as error:
            if not retryable_transport(error):
                raise
            await operation.retry(reason="transport")


async def _cached(path, digest, size):
    from .cache import _regular_open
    from .download import ArtifactError
    try:
        with _regular_open(path) as file:
            if os.fstat(file.fileno()).st_size != size:
                return None
            raw = bytearray()
            while chunk := file.read(64 * 1024):
                raw.extend(chunk)
                if len(raw) > size:
                    return None
                await asyncio.sleep(0)
        raw = bytes(raw)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            return None
        _validate_jar(raw)
        return raw
    except (OSError, ArtifactError, BridgeResourceError):
        return None


async def _local_bytes(local):
    from .cache import _regular_open
    # Only an initially absent path selects Release. Linked, corrupt, unreadable
    # or concurrently removed files fail closed instead of silently falling back.
    try:
        local.path.lstat()
    except FileNotFoundError:
        return None
    with _regular_open(local.path) as file:
        if os.fstat(file.fileno()).st_size != local.size:
            raise BridgeResourceError("Local bridge digest or size mismatch")
        raw = bytearray()
        while chunk := file.read(64 * 1024):
            raw.extend(chunk)
            if len(raw) > local.size:
                raise BridgeResourceError("Local bridge digest or size mismatch")
            await asyncio.sleep(0)
    raw = bytes(raw)
    if len(raw) != local.size or hashlib.sha256(raw).hexdigest() != local.sha256:
        raise BridgeResourceError("Local bridge digest or size mismatch")
    _validate_jar(raw)
    return raw


async def _ensure(version, cache_dir, operation, local, credentials):
    filename = "editor-bridge-lp-" + version + ".jar"
    if local is not None:
        raw = await _local_bytes(local)
        if raw is not None:
            return BridgeResource(filename, local.sha256, raw)
    if not credentials:
        credentials.append(_github_token())
    tag, token, root = release_tag(), credentials[0], Path(cache_dir)
    import aiohttp
    from .cache import (_async_lock, _ProcessLock, _sync_directory, _validate_cache_directory)
    async with aiohttp.ClientSession(auto_decompress=False, trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(), timeout=aiohttp.ClientTimeout(total=None)) as session:
        session._retry_connection = False
        raw = await _read(session, _API + "/releases/tags/" + tag, operation, limit=_MAX_METADATA, token=token)
        digest, size, url = _asset(raw, tag, filename)
        if local is not None and (digest != local.sha256 or size != local.size):
            raise BridgeResourceError("Release bridge does not match expected local source digest or size")
        _validate_cache_directory(root)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        _validate_cache_directory(root)
        target = root / (digest + ".jar")
        async with _async_lock(target):
            async with _ProcessLock(root / (digest + ".lock")):
                raw = await _cached(target, digest, size)
                if raw is not None:
                    return BridgeResource(filename, digest, raw)
                fd, name = tempfile.mkstemp(prefix=".bridge-", dir=root)
                attempt = Path(name)
                try:
                    with os.fdopen(fd, "w+b") as output:
                        raw = await _read(session, url, operation, limit=size, output=output)
                        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
                            raise BridgeResourceError("Release bridge digest or size mismatch")
                        _validate_jar(raw)
                        output.flush()
                        os.fsync(output.fileno())
                    if not operation.budget.remaining:
                        from .retry import ReadRetryExhausted
                        raise ReadRetryExhausted("read_deadline")
                    os.replace(attempt, target)
                    _sync_directory(root)
                    return BridgeResource(filename, digest, raw)
                finally:
                    attempt.unlink(missing_ok=True)


def _budget(timeout):
    from .retry import ReadRetryBudgetAsync
    return ReadRetryBudgetAsync(timeout=timeout, rate_limit_delays=(20, 40, 60), deadline_cap=600.0)


async def ensure_bridge_resource(version: str, cache_dir: Path, *, timeout: float = 240.0,
                                 local: LocalBridge | None = None) -> BridgeResource:
    """Use a verified explicit local bridge, or the same fresh Release authority.

    Reject unsupported LP versions and invalid descriptors before I/O. Missing
    local files use Release with the descriptor's expected source digest/size;
    bad present files never fall back. Without a descriptor cache hits still
    require fresh API metadata. All work shares <=4 transient attempts, <=32
    GET calls and one deadline (default 240s, cap 600s). GitHub GET rate limits
    wait 20/40/60s, or longer valid Retry-After values, never clipped to time left.
    """
    from .versions import resolve_version
    try:
        if not isinstance(version, str) or resolve_version(version).version != version:
            raise ValueError
    except (ValueError, TypeError):
        raise BridgeResourceError("Unsupported LuckPerms bridge version") from None
    _local_descriptor(local, "editor-bridge-lp-" + version + ".jar")
    import aiohttp
    from .download import ArtifactError
    from .retry import ReadRetryExhausted
    try:
        budget = _budget(timeout)
        credentials = []  # Lazy read once, even if the session-open operation retries.
        return await budget.run(lambda op: _ensure(version, cache_dir, op, local, credentials))
    except ReadRetryExhausted as error:
        raise BridgeResourceError(str(error)) from None
    except (ArtifactError, aiohttp.ClientError, OSError, ValueError, TypeError):
        raise BridgeResourceError("Bridge transport, cache or policy failure") from None
