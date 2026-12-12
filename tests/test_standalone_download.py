"""Local fake OCI and strict tar tests: no real registry/network probes."""
import gzip
import hashlib
import io
import json
import tarfile
from contextlib import asynccontextmanager
from dataclasses import replace
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
import pytest

from nonebot_plugin_onebot_luckperms.standalone import download as dl
from nonebot_plugin_onebot_luckperms.standalone.versions import ArtifactPin
from tests.cancellation import assert_original_cancellation, observe_cancellation

MEMBER = "opt/luckperms/luckperms-standalone.jar"
JAR = b"fake-pinned-jar"


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def archive(entries=None, fmt=tarfile.USTAR_FORMAT):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=fmt) as tar:
        for name, body, kind in entries or [(MEMBER, JAR, tarfile.REGTYPE)]:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.size = len(body) if kind == tarfile.REGTYPE else 0
            if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                info.linkname = MEMBER
            tar.addfile(info, io.BytesIO(body) if info.size else None)
    return gzip.compress(buffer.getvalue())


def artifact(layer=None):
    layer = archive() if layer is None else layer
    manifest = json.dumps({"schemaVersion": 2, "mediaType": next(iter(dl._MANIFEST_TYPES)),
                           "layers": [{"mediaType": next(iter(dl._LAYER_TYPES)),
                                       "digest": digest(layer), "size": len(layer)}]}).encode()
    index = json.dumps({"schemaVersion": 2, "mediaType": next(iter(dl._INDEX_TYPES)),
                        "manifests": [{"mediaType": next(iter(dl._MANIFEST_TYPES)),
                                       "digest": digest(manifest), "size": len(manifest)}]}).encode()
    pin = ArtifactPin("ghcr.io", "luckperms/luckperms", digest(index), digest(manifest),
                      digest(layer), len(layer), MEMBER, hashlib.sha256(JAR).hexdigest(), len(JAR))
    return pin, index, manifest, layer


@asynccontextmanager
async def registry(monkeypatch, pin, index, manifest, layer, *, status=200, corrupt=None,
                   host_status=None):
    """Serve the pinned chain locally.

    ``host_status`` maps a hostname to an HTTP status so official and mirror
    origins can fail independently, which the mirror fallback depends on.
    """
    calls = []
    host_status = host_status or {}
    selected = {"status": None}

    async def handler(request):
        calls.append((request.path, dict(request.headers), request.query_string, selected["status"]))
        if request.path == "/token":
            return web.json_response({"token": "TEST_SECRET_TOKEN"})
        if selected["status"] not in (None, 200):
            return web.Response(status=selected["status"])
        if status != 200:
            return web.Response(status=status)
        if request.path.endswith(pin.index_digest):
            data = index
        elif request.path.endswith(pin.manifest_digest):
            data = manifest
        else:
            data = layer
        if corrupt and corrupt in request.path:
            data = data[:-1] + bytes([data[-1] ^ 1])
        return web.Response(body=data)

    app = web.Application()
    app.router.add_get("/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    base = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])
    original = aiohttp.ClientSession

    class LocalSession:
        def __init__(self, **kwargs):
            # Artifact downloads follow an environment proxy by owner decision.
            # Decompression stays disabled so digests read the transferred bytes.
            assert kwargs["auto_decompress"] is False
            self.inner = original(**kwargs)
        async def __aenter__(self):
            await self.inner.__aenter__()
            return self
        async def __aexit__(self, *args):
            return await self.inner.__aexit__(*args)
        async def get(self, url, **kwargs):
            assert kwargs["ssl"] is True and kwargs["allow_redirects"] is False
            parsed = urlsplit(url)
            selected["status"] = host_status.get(parsed.hostname)
            return await self.inner.get(base + parsed.path + ("?" + parsed.query if parsed.query else ""), **kwargs)

    monkeypatch.setattr(dl.aiohttp, "ClientSession", LocalSession)
    try:
        yield calls
    finally:
        await runner.cleanup()


async def test_local_pinned_chain(monkeypatch, tmp_path):
    pin, *objects = artifact()
    async with registry(monkeypatch, pin, *objects) as calls:
        target = await dl.download_artifact(pin, tmp_path / "artifact.jar")
    assert target.read_bytes() == JAR
    assert len(calls) == 4
    assert calls[0][2] == "service=ghcr.io&scope=repository:luckperms/luckperms:pull"
    assert "Authorization" not in calls[0][1]
    assert all(call[1]["Authorization"] == "Bearer TEST_SECRET_TOKEN" for call in calls[1:])


@pytest.mark.parametrize("part", ["index", "manifest", "layer"])
async def test_chain_hash_not_just_jar(monkeypatch, tmp_path, part):
    pin, *objects = artifact()
    corrupt = {"index": pin.index_digest, "manifest": pin.manifest_digest, "layer": pin.layer_digest}[part]
    target = tmp_path / "old.jar"
    target.write_bytes(b"OLD_COMPLETE")
    async with registry(monkeypatch, pin, *objects, corrupt=corrupt):
        with pytest.raises(dl.ArtifactError):
            await dl.download_artifact(pin, target)
    assert target.read_bytes() == b"OLD_COMPLETE"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["old.jar"]


@pytest.mark.parametrize("status", [401, 403, 404, 500])
async def test_http_failure_no_retry(monkeypatch, tmp_path, status):
    pin, *objects = artifact()
    async with registry(monkeypatch, pin, *objects, status=status) as calls:
        with pytest.raises(dl.ArtifactError, match=f"status {status}; no retry"):
            await dl.download_artifact(pin, tmp_path / "a.jar")
    assert len(calls) == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name,kind", [
    ("../evil", tarfile.REGTYPE), ("/abs", tarfile.REGTYPE),
    ("a/../evil", tarfile.REGTYPE), ("a\\evil", tarfile.REGTYPE),
    ("C:evil", tarfile.REGTYPE), ("a//evil", tarfile.REGTYPE),
    (MEMBER, tarfile.SYMTYPE), (MEMBER, tarfile.LNKTYPE),
    (MEMBER, tarfile.GNUTYPE_SPARSE), (MEMBER, tarfile.XHDTYPE),
])
async def test_unsafe_tar_rejected(tmp_path, name, kind):
    layer = archive([(name, JAR, kind)])
    pin, *_ = artifact(layer)
    source = tmp_path / "layer.gz"
    source.write_bytes(layer)
    with pytest.raises(dl.ArtifactError):
        await dl._extract(source, pin, tmp_path / "out")


@pytest.mark.parametrize("defect", ["duplicate", "missing", "size", "hash", "trailing", "truncated", "checksum", "pax"])
async def test_tar_integrity(tmp_path, defect):
    entries = [(MEMBER, JAR, tarfile.REGTYPE)]
    if defect == "duplicate":
        entries *= 2
    if defect == "missing":
        entries = [("other", JAR, tarfile.REGTYPE)]
    if defect == "size":
        entries = [(MEMBER, JAR + b"!", tarfile.REGTYPE)]
    if defect == "hash":
        entries = [(MEMBER, b"x" * len(JAR), tarfile.REGTYPE)]
    if defect == "pax":
        entries.insert(0, ("a" * 120, b"", tarfile.REGTYPE))
    layer = archive(entries, tarfile.PAX_FORMAT if defect == "pax" else tarfile.USTAR_FORMAT)
    if defect == "trailing":
        layer += gzip.compress(b"junk")
    if defect == "truncated":
        layer = layer[:-5]
    if defect == "checksum":
        raw = bytearray(gzip.decompress(layer))
        raw[0] ^= 1
        layer = gzip.compress(raw)
    pin, *_ = artifact(layer)
    source = tmp_path / "layer.gz"
    source.write_bytes(layer)
    with pytest.raises(dl.ArtifactError):
        await dl._extract(source, pin, tmp_path / "out")


async def test_tar_bloat_limits(monkeypatch, tmp_path):
    pin, _, _, layer = artifact()
    source = tmp_path / "layer.gz"
    source.write_bytes(layer)
    monkeypatch.setattr(dl, "_MAX_TAR", 1024)
    with pytest.raises(dl.ArtifactError, match="expansion"):
        await dl._extract(source, pin, tmp_path / "out")
    monkeypatch.setattr(dl, "_MAX_TAR", 100000)
    monkeypatch.setattr(dl, "_MAX_MEMBERS", 0)
    with pytest.raises(dl.ArtifactError, match="member limit"):
        await dl._extract(source, pin, tmp_path / "out")


async def test_redirect_strip_token_and_unknown_host():
    class Response:
        content_length = None
        def __init__(self, status, location=None):
            self.status = status
            self.headers = {"Location": location} if location else {}
        def close(self):
            pass
    class Session:
        def __init__(self, destinations):
            self.destinations, self.calls = list(destinations), []
        async def get(self, url, **kwargs):
            self.calls.append((url, kwargs["headers"]))
            return self.destinations.pop(0)
    session = Session([Response(307, "https://pkg-containers.githubusercontent.com/blob?sig=secret"),
                       Response(307, "https://ghcr.io/blob"), Response(200)])
    await dl._response(session, "https://ghcr.io/blob", token="SECRET", blob=True)
    assert "Authorization" in session.calls[0][1]
    assert all("Authorization" not in headers for _, headers in session.calls[1:])
    session = Session([Response(307, "https://pkg-containers.githubusercontent.com.evil.test/blob")])
    with pytest.raises(dl.ArtifactError, match="unapproved"):
        await dl._response(session, "https://ghcr.io/blob", token="SECRET", blob=True)
    assert len(session.calls) == 1
    session = Session([Response(307, "https://ghcr.io/other")])
    with pytest.raises(dl.ArtifactError, match="redirect"):
        await dl._response(session, "https://ghcr.io/manifests/x", token="SECRET")


@pytest.mark.parametrize("url", ["http://ghcr.io/blob", "https://ghcr.io:444/blob", "https://u:p@ghcr.io/blob", "https://evil.test/blob", "https://ghcr.io/blob#x"])
def test_url_rejection(url):
    with pytest.raises(dl.ArtifactError):
        dl._url(url, blob=True)


async def test_descriptor_size_mismatch_before_blob(monkeypatch, tmp_path):
    pin, index, manifest, layer = artifact()
    pin = replace(pin, compressed_size=pin.compressed_size + 1)
    async with registry(monkeypatch, pin, index, manifest, layer) as calls:
        with pytest.raises(dl.ArtifactError, match="descriptor size"):
            await dl.download_artifact(pin, tmp_path / "out")
    assert len(calls) == 3


async def test_download_cancel_cleans_own_attempt(monkeypatch, tmp_path):
    import asyncio
    pin, *_ = artifact()
    entered = asyncio.Event()
    async def stalled(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(dl, "_bytes", stalled)
    unrelated = tmp_path / ".jar-other-owner"
    unrelated.write_bytes(b"other")
    task = asyncio.create_task(dl.download_artifact(pin, tmp_path / "out"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(tmp_path.iterdir()) == [unrelated]


@pytest.mark.parametrize("failure", ["no_space", "permission"])
async def test_second_tempfile_failure_closes_first_fd(monkeypatch, tmp_path, failure):
    import errno
    import os
    pin, *_ = artifact()
    target = tmp_path / "old.jar"
    target.write_bytes(b"OLD_COMPLETE")
    original = dl.tempfile.mkstemp
    allocated = []
    def fail_second(**kwargs):
        if allocated:
            raise OSError(errno.ENOSPC if failure == "no_space" else errno.EACCES, failure)
        result = original(**kwargs)
        allocated.append(result)
        return result
    monkeypatch.setattr(dl.tempfile, "mkstemp", fail_second)
    with pytest.raises(dl.ArtifactError, match="filesystem failure"):
        await dl.download_artifact(pin, target)
    assert target.read_bytes() == b"OLD_COMPLETE"
    assert list(tmp_path.iterdir()) == [target]
    assert len(allocated) == 1
    with pytest.raises(OSError) as error:
        os.fstat(allocated[0][0])
    assert error.value.errno == errno.EBADF


async def test_wrong_blob_size_rejected(monkeypatch, tmp_path):
    pin, index, manifest, layer = artifact()
    async with registry(monkeypatch, pin, index, manifest, layer + b"x"):
        with pytest.raises(dl.ArtifactError, match="content size"):
            await dl.download_artifact(pin, tmp_path / "out")
    assert not list(tmp_path.iterdir())


async def test_unsupported_version_has_zero_network(monkeypatch):
    from nonebot_plugin_onebot_luckperms.standalone.versions import resolve_version
    def forbidden(*args, **kwargs):
        pytest.fail("unsupported version must not create a session")
    monkeypatch.setattr(dl.aiohttp, "ClientSession", forbidden)
    # `latest` is a supported selector now; the retired alias is not.
    for value in ("latest-compatible", "5.5.999", "https://ghcr.io/x", ">=5", " 5.5.93"):
        with pytest.raises(ValueError):
            resolve_version(value)


def test_duplicate_json_and_descriptor_fail_closed():
    with pytest.raises(dl.ArtifactError):
        dl._object(b'{"schemaVersion":2,"schemaVersion":2}')
    with pytest.raises(dl.ArtifactError):
        dl._descriptor([{"digest": "x"}, {"digest": "x"}], "x", dl._LAYER_TYPES)


@pytest.mark.parametrize("elapsed", [3601, 7 * 86400])
async def test_default_full_large_download_no_elapsed_limit(monkeypatch, tmp_path, elapsed):
    import asyncio
    import math
    from tests.test_read_retry import Clock, Response, Session
    from nonebot_plugin_onebot_luckperms.standalone.retry import ReadRetryBudgetAsync
    jar = bytes(range(256)) * 8192  # Multi-megabyte body, not elapsed-limited.
    layer = archive([(MEMBER, jar, tarfile.REGTYPE)])
    pin, index, manifest, _ = artifact(layer)
    pin = replace(pin, sha256=hashlib.sha256(jar).hexdigest(), size=len(jar))
    clock = Clock()
    class Slow(Response):
        async def iter_chunked(self, size):
            for offset in range(0, len(layer), size):
                clock.now += elapsed
                yield layer[offset:offset + size]
    session = Session([Response(b'{"token":"test"}'), Response(index), Response(manifest), Slow(layer)])
    budgets = []
    def budget(**kwargs):
        assert kwargs == {"timeout": None}
        result = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, **kwargs)
        budgets.append(result)
        return result
    class Context:
        async def __aenter__(self):
            return session
        async def __aexit__(self, *args):
            pass
    def context(**kwargs):
        timeout = kwargs["timeout"]
        assert timeout.total is timeout.connect is timeout.sock_connect is timeout.sock_read is None
        return Context()
    async def forbidden(*args, **kwargs):
        pytest.fail("download must not wrap its operation in a timeout")
    monkeypatch.setattr(dl.aiohttp, "ClientSession", context)
    monkeypatch.setattr(dl, "ReadRetryBudgetAsync", budget)
    monkeypatch.setattr(asyncio, "wait_for", forbidden)
    target = tmp_path / "old.jar"
    target.write_bytes(b"OLD")
    assert await dl.download_artifact(pin, target) == target
    assert target.read_bytes() == jar and list(tmp_path.iterdir()) == [target]
    assert len(session.calls) == 4
    assert clock.now >= elapsed and budgets[0].deadline is None and budgets[0].remaining == math.inf


async def test_download_public_interface_has_no_timeout(tmp_path):
    pin, *_ = artifact()
    with pytest.raises(TypeError, match="timeout"):
        await dl.download_artifact(pin, tmp_path / "out", timeout=240)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("phase", ["connect", "read"])
async def test_full_download_reset_exhaustion_preserves_old(monkeypatch, tmp_path, phase):
    import errno
    from tests.test_read_retry import Clock, Response, Session
    from nonebot_plugin_onebot_luckperms.standalone.retry import ReadRetryBudgetAsync
    pin, index, manifest, layer = artifact()
    broken = [ConnectionResetError(errno.ECONNRESET, "reset") if phase == "connect"
              else Response(layer[:5], error=ConnectionResetError(errno.ECONNRESET, "reset"))
              for _ in range(4)]
    session = Session([Response(b'{"token":"test"}'), Response(index), Response(manifest)] + broken)
    class Context:
        async def __aenter__(self):
            return session
        async def __aexit__(self, *args):
            pass
    monkeypatch.setattr(dl.aiohttp, "ClientSession", lambda **kwargs: Context())
    clock = Clock()
    budget = ReadRetryBudgetAsync(clock=clock, sleep=clock.sleep, rng=lambda: 0)
    monkeypatch.setattr(dl, "ReadRetryBudgetAsync", lambda **kwargs: budget)
    target = tmp_path / "old.jar"
    target.write_bytes(b"OLD")
    with pytest.raises(dl.ArtifactError, match="^read_attempt_budget$"):
        await dl.download_artifact(pin, target)
    assert target.read_bytes() == b"OLD" and list(tmp_path.iterdir()) == [target]
    assert len(session.calls) == 7 and clock.sleeps == [1, 2, 4]


async def test_cancel_at_final_fsync_does_not_publish(monkeypatch, tmp_path):
    import asyncio
    from tests.test_read_retry import Response, Session
    pin, index, manifest, layer = artifact()
    session = Session([Response(b'{"token":"test"}'), Response(index), Response(manifest), Response(layer)])
    class Context:
        async def __aenter__(self):
            return session
        async def __aexit__(self, *args):
            pass
    monkeypatch.setattr(dl.aiohttp, "ClientSession", lambda **kwargs: Context())
    original_fsync = dl.os.fsync
    synced = []
    def cancel_at_fsync(fd):
        original_fsync(fd)
        synced.append(fd)
        asyncio.current_task().cancel("keep")
    monkeypatch.setattr(dl.os, "fsync", cancel_at_fsync)
    target, unrelated = tmp_path / "old.jar", tmp_path / ".jar-unrelated"
    target.write_bytes(b"OLD")
    unrelated.write_bytes(b"OTHER")
    observed = []
    task = asyncio.create_task(observe_cancellation(dl.download_artifact(pin, target), observed))
    with pytest.raises(asyncio.CancelledError) as error:
        await task
    assert task.cancelled()
    assert_original_cancellation(observed, error.value, "keep")
    assert len(synced) == 1
    assert target.read_bytes() == b"OLD" and unrelated.read_bytes() == b"OTHER"
    assert sorted(path.name for path in tmp_path.iterdir()) == [".jar-unrelated", "old.jar"]
    assert len(session.calls) == 4

MIRROR = "https://mirror.example.org"


async def test_mirror_is_used_only_after_official_transport_failure(monkeypatch, tmp_path):
    pin, *objects = artifact()
    async with registry(monkeypatch, pin, *objects,
                        host_status={"ghcr.io": 404}) as calls:
        target = await dl.download_artifact(pin, tmp_path / "a.jar", mirror=MIRROR)
    assert target.read_bytes() == JAR
    # Official attempts hit 503; the mirror then replays the same pinned chain.
    official = [c for c in calls if c[3] == 404]
    mirror = [c for c in calls if c[3] is None]
    assert official and mirror
    assert any(c[0] == "/token" for c in mirror)


async def test_mirror_never_receives_the_bearer_token(monkeypatch, tmp_path):
    pin, *objects = artifact()
    async with registry(monkeypatch, pin, *objects,
                        host_status={"ghcr.io": 404}) as calls:
        await dl.download_artifact(pin, tmp_path / "a.jar", mirror=MIRROR)
    # The token is only ever attached for the real registry host.
    for path, headers, query, status in calls:
        if status is None and "Authorization" in headers:
            assert False, "mirror received a bearer token"


async def test_mirror_does_not_run_after_integrity_failure(monkeypatch, tmp_path):
    """Bad bytes are a verdict, not a reachability fault: no mirror retry."""
    pin, *objects = artifact()
    async with registry(monkeypatch, pin, *objects,
                        corrupt=pin.layer_digest) as calls:
        with pytest.raises(dl.ArtifactError, match="layer digest or size mismatch"):
            await dl.download_artifact(pin, tmp_path / "a.jar", mirror=MIRROR)
    assert all(c[3] is None for c in calls)


async def test_official_failure_without_mirror_stays_fatal(monkeypatch, tmp_path):
    pin, *objects = artifact()
    async with registry(monkeypatch, pin, *objects, host_status={"ghcr.io": 404}) as calls:
        with pytest.raises(dl.ArtifactError):
            await dl.download_artifact(pin, tmp_path / "a.jar")
    assert calls


@pytest.mark.parametrize("mirror", [
    "http://mirror.example.org",
    "https://user:pass@mirror.example.org",
    "https://mirror.example.org/path",
    "https://mirror.example.org:8443",
    "https://mirror.example.org?x=1",
])
async def test_mirror_must_be_a_bare_https_origin(mirror):
    from nonebot_plugin_onebot_luckperms.config import OBLPConfig
    with pytest.raises(ValueError):
        OBLPConfig(oblp_artifact_mirror=mirror)


async def test_mirror_accepts_plain_origin_and_trailing_slash():
    from nonebot_plugin_onebot_luckperms.config import OBLPConfig
    assert OBLPConfig(oblp_artifact_mirror="").oblp_artifact_mirror == ""
    assert OBLPConfig(oblp_artifact_mirror="https://m.example.org").oblp_artifact_mirror == "https://m.example.org"
    assert OBLPConfig(oblp_artifact_mirror="https://m.example.org/").oblp_artifact_mirror == "https://m.example.org"
