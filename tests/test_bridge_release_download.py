"""Offline GitHub release authority/transport tests; no Github or JVM runs."""
import asyncio
import errno
import inspect
import math
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import aiohttp
import pytest

from nonebot_plugin_onebot_luckperms.standalone import loader, cache
from nonebot_plugin_onebot_luckperms.standalone.retry import ReadRetryBudgetAsync
from tests.cancellation import observe_cancellation, assert_original_cancellation


TAG = "v0.2.0"
FILENAME = "editor-bridge-lp-5.5.93.jar"
URL = "https://github.com/XChen446/nonebot-plugin-onebot-luckperms/releases/download/" + TAG + "/" + FILENAME
MIRROR_URL = "https://gh-proxy.org/" + URL
COM_MIRROR_URL = "https://gh-proxy.com/" + URL
API_URL = "https://api.github.com/repos/XChen446/nonebot-plugin-onebot-luckperms/releases/tags/" + TAG


def jar_bytes(extra=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as jar:
        def write(name, content):
            jar.writestr(zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0)), content)
        write("extension.json", '{"class":"org.oblp.editorbridge.EditorBridgeExtension"}')
        for name in ("EditorBridgeExtension", "LpProfile", "BridgeServer"):
            write("org/oblp/editorbridge/" + name + ".class", b"offline-test")
        if extra:
            write(extra, b"forbidden")
    return output.getvalue()


JAR = jar_bytes()
SHA = hashlib.sha256(JAR).hexdigest()


def manifest(body=JAR):
    return {"tag_name": TAG, "draft": False, "prerelease": False, "assets": [{
        "id": 42, "name": FILENAME, "state": "uploaded", "size": len(body),
        "digest": "sha256:" + hashlib.sha256(body).hexdigest(),
        "browser_download_url": URL,
        "url": "https://api.github.com/repos/XChen446/nonebot-plugin-onebot-luckperms/releases/assets/42",
    }]}


class Response:
    def __init__(self, body=b"", *, status=200, headers=None, error=None, length=None):
        self.body = json.dumps(body).encode() if isinstance(body, dict) else body
        self.status, self.headers, self.error = status, headers or {}, error
        self.content_length, self.closed, self.content = length, False, self
    async def iter_chunked(self, size):
        for offset in range(0, len(self.body), size):
            yield self.body[offset:offset + size]
        if self.error:
            raise self.error
    def close(self):
        self.closed = True


class Session:
    def __init__(self, responses):
        self.responses, self.calls, self.closed = list(responses), [], False
        self._retry_connection = True
    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses.pop(0) if self.responses else pytest.fail("unexpected extra request: " + url)
        if isinstance(response, BaseException):
            raise response
        return response
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        self.closed = True


class Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []
    def __call__(self):
        return self.now
    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
    def budget(self, **kwargs):
        return ReadRetryBudgetAsync(clock=self, sleep=self.sleep, rng=lambda: 0, **kwargs)


@pytest.fixture(autouse=True)
def installed_version(monkeypatch):
    monkeypatch.setattr(loader.metadata, "version", lambda name: "0.2.0")
    monkeypatch.delenv("GH_TOKEN", raising=False)


def transport(monkeypatch, responses, *, clock=None, **policy):
    session, options = Session(responses), []
    def factory(**kwargs):
        options.append(kwargs)
        return session
    monkeypatch.setattr(aiohttp, "ClientSession", factory)
    clock = clock or Clock()
    budget = clock.budget(**{"timeout": None, "rate_limit_delays": (20, 40, 60), **policy})
    monkeypatch.setattr(loader, "_budget", lambda: budget)
    return session, options, budget, clock


async def test_fixed_release_anonymous_and_fresh_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1234")
    monkeypatch.setenv("GITHUB_TOKEN", "do-not-forward")
    session, options, budget, _ = transport(monkeypatch, [Response(manifest()), Response(JAR), Response(manifest())])
    first = await loader.ensure_bridge_resource("5.5.93", tmp_path)
    second = await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert first == second == loader.BridgeResource(FILENAME, SHA, JAR)
    assert [call[0] for call in session.calls] == [API_URL, MIRROR_URL, API_URL]
    assert (tmp_path / (SHA + ".jar")).read_bytes() == JAR
    assert sorted(p.suffix for p in tmp_path.iterdir()) == [".jar", ".lock"]
    assert budget.requests == 3 and session._retry_connection is False
    for option in options:
        # Environment proxies are honoured by owner decision. Decompression,
        # cookies and the absence of an elapsed-time cap stay constrained.
        assert option["auto_decompress"] is False
        assert isinstance(option["cookie_jar"], aiohttp.DummyCookieJar)
        assert all(getattr(option["timeout"], field) is None
                   for field in ("total", "connect", "sock_connect", "sock_read"))
    assert all(call[1]["allow_redirects"] is False and call[1]["ssl"] is True
               and "Authorization" not in call[1]["headers"] and "Cookie" not in call[1]["headers"]
               for call in session.calls)
    assert session.closed


@pytest.mark.parametrize("version", [None, "", "latest-compatible", "5.5.94", "https://invalid/secret", 12])
async def test_unsupported_before_any_io(monkeypatch, tmp_path, version):
    def forbidden(*args, **kwargs):
        pytest.fail("must reject version before I/O")
    monkeypatch.setattr(loader.metadata, "version", forbidden)
    monkeypatch.setattr(aiohttp, "ClientSession", forbidden)
    with pytest.raises(loader.BridgeResourceError, match="Unsupported"):
        await loader.ensure_bridge_resource(version, tmp_path / "missing")
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("version", ["0.1.99", "0.2.0rc1", "0.2.0.dev1", "0.2.0+local", "0.2.0.post1", "v0.2.0", "00.2.0", "0.2", "0.2.0\n", None])
def test_package_tag_stable_only(monkeypatch, version):
    monkeypatch.setattr(loader.metadata, "version", lambda name: version)
    with pytest.raises(loader.BridgeResourceError):
        loader.release_tag()


@pytest.mark.parametrize("version", ["0.2.0", "0.2.1", "1.0.0", "20.12.345"])
def test_package_tag_not_lp_version(monkeypatch, version):
    names = []
    monkeypatch.setattr(loader.metadata, "version", lambda name: names.append(name) or version)
    assert loader.release_tag() == "v" + version
    assert names == ["nonebot-plugin-onebot-luckperms"]


async def test_missing_package_no_network(monkeypatch, tmp_path):
    def missing(name):
        raise loader.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(loader.metadata, "version", missing)
    session, *_ = transport(monkeypatch, [])
    with pytest.raises(loader.BridgeResourceError, match="stable release"):
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert session.calls == []


@pytest.mark.parametrize("case", ["digest_missing", "digest_null", "digest_upper", "size_zero", "size_bool",
    "size_big", "size_negative", "state", "draft", "prerelease", "wrong_tag", "missing_asset",
    "duplicate_asset", "assets_limit", "wrong_browser", "wrong_api", "missing_api", "wrong_id"])
async def test_metadata_fail_closed_before_cache(monkeypatch, tmp_path, case):
    obj = manifest()
    asset = obj["assets"][0]
    if case == "digest_missing": del asset["digest"]
    elif case == "digest_null": asset["digest"] = None
    elif case == "digest_upper": asset["digest"] = "sha256:" + "A" * 64
    elif case.startswith("size_"): asset["size"] = {"zero": 0, "bool": True, "big": 8 * 1024 * 1024 + 1, "negative": -1}[case[5:]]
    elif case == "state": asset["state"] = "new"
    elif case in {"draft", "prerelease"}: obj[case] = True
    elif case == "wrong_tag": obj["tag_name"] = "v5.5.93"
    elif case == "missing_asset": obj["assets"] = []
    elif case == "duplicate_asset": obj["assets"].append(dict(asset))
    elif case == "assets_limit": obj["assets"] += [{}] * 128
    elif case == "wrong_browser": asset["browser_download_url"] = URL.replace("XChen446", "attacker")
    elif case == "wrong_api": asset["url"] += "?token=secret"
    elif case == "missing_api": del asset["url"]
    elif case == "wrong_id": asset["id"] = True
    session, *_ = transport(monkeypatch, [Response(obj)])
    root = tmp_path / "uncreated"
    with pytest.raises(loader.BridgeResourceError, match="metadata"):
        await loader.ensure_bridge_resource("5.5.93", root)
    assert len(session.calls) == 1 and not root.exists()


@pytest.mark.parametrize("body", [b'{"tag_name":"v0.2.0","tag_name":"v0.2.0"}', b"[]", b"{", b'{"x":NaN}', b"x" * (1024 * 1024 + 1)], ids=["duplicate", "array", "broken", "nan", "oversized"])
async def test_bounded_duplicate_json_rejected(monkeypatch, tmp_path, body):
    response = Response(body)
    session, *_ = transport(monkeypatch, [response])
    with pytest.raises(loader.BridgeResourceError):
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert len(session.calls) == 1 and response.closed


@pytest.mark.parametrize("location", ["http://github.com/a", "https://github.com.evil.invalid/a", "https://user@github.com/a",
    "https://github.com:443/a", "https://github.com/a#frag", "https://github.com/a#", "https://github.com/\nsecret",
    "https://github.com/\\secret", "https://api.github.com/a", "/relative", "https://objects.githubusercontent.com:444/a"])
async def test_redirect_authority_rejected_safely(monkeypatch, tmp_path, location):
    response = Response(status=302, headers={"Location": location})
    session, *_ = transport(monkeypatch, [Response(manifest()), response, Response(status=404)])
    with pytest.raises(loader.BridgeResourceError) as error:
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert "secret" not in str(error.value) and "https:" not in str(error.value)
    assert [c[0] for c in session.calls] == [API_URL, MIRROR_URL, URL] and response.closed
    assert not list(tmp_path.glob("*.jar")) and not list(tmp_path.glob(".bridge-*"))


async def test_three_approved_redirects_no_auth(monkeypatch, tmp_path):
    urls = ["https://release-assets.githubusercontent.com/a?signature=secret",
            "https://objects.githubusercontent.com/b", "https://github.com/c"]
    redirects = [Response(status=307, headers={"Location": url}) for url in urls]
    session, *_ = transport(monkeypatch, [Response(manifest()), *redirects, Response(JAR)])
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert [call[0] for call in session.calls] == [API_URL, MIRROR_URL, *urls]
    assert all("Authorization" not in call[1]["headers"] for call in session.calls)
    assert all(response.closed for response in redirects)


@pytest.mark.parametrize("metadata_redirect", [False, True])
async def test_metadata_no_redirect_asset_max_three(monkeypatch, tmp_path, metadata_redirect):
    redirects = [Response(status=302, headers={"Location": "https://github.com/a"}) for _ in range(4)]
    responses = redirects[:1] if metadata_redirect else [Response(manifest()), *redirects, *[Response(status=302, headers={"Location": "https://github.com/a"}) for _ in range(4)]]
    session, *_ = transport(monkeypatch, responses)
    with pytest.raises(loader.BridgeResourceError, match="redirect"):
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert len(session.calls) == (1 if metadata_redirect else 9)
    assert all(r.closed for r in responses)


@pytest.mark.parametrize("body,length", [(b"wrong", None), (JAR + b"x", None), (JAR[:-1], None), (JAR, 1)])
async def test_hash_size_failure_preserves_old(monkeypatch, tmp_path, body, length):
    target, other = tmp_path / (SHA + ".jar"), tmp_path / ".bridge-other"
    target.write_bytes(b"old")
    other.write_bytes(b"other")
    session, *_ = transport(monkeypatch, [Response(manifest()), Response(body, length=length), Response(body, length=length)])
    with pytest.raises(loader.BridgeResourceError):
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert target.read_bytes() == b"old" and other.read_bytes() == b"other"
    assert list(tmp_path.glob(".bridge-*")) == [other] and len(session.calls) == 3


@pytest.mark.parametrize("extra", ["me/lucko/Engine.class", "net/luckperms/Api.class", "engine.jar", "../bad", "nested/engine.JARINJAR"])
async def test_jar_structure_required_and_no_bundled_engine(monkeypatch, tmp_path, extra):
    body = jar_bytes(extra)
    transport(monkeypatch, [Response(manifest(body)), Response(body), Response(body)])
    with pytest.raises(loader.BridgeResourceError, match="invalid or contains"):
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert not list(tmp_path.glob("*.jar"))


async def test_corrupt_hit_repair_no_sidecar_authority(monkeypatch, tmp_path):
    target = tmp_path / (SHA + ".jar")
    target.write_bytes(b"x" * len(JAR))
    sidecar = tmp_path / (SHA + ".json")
    sidecar.write_text(json.dumps({"sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "size": len(JAR)}))
    transport(monkeypatch, [Response(manifest()), Response(JAR)])
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert target.read_bytes() == JAR and sidecar.exists()


async def test_cached_jar_structure_rechecked(monkeypatch, tmp_path):
    body = jar_bytes("engine.jar")
    sha = hashlib.sha256(body).hexdigest()
    target = tmp_path / (sha + ".jar")
    target.write_bytes(body)
    session, *_ = transport(monkeypatch, [Response(manifest(body)), Response(body), Response(body)])
    with pytest.raises(loader.BridgeResourceError):
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert target.read_bytes() == body and len(session.calls) == 3


async def test_metadata_mirror_official_own_operations_shared_stats(monkeypatch, tmp_path):
    responses = [Response(status=503), Response(manifest())]
    responses += [Response(status=502) for _ in range(4)]
    responses += [Response(status=429) for _ in range(3)] + [Response(JAR)]
    session, _, budget, clock = transport(monkeypatch, responses)
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert [c[0] for c in session.calls] == [API_URL] * 2 + [MIRROR_URL] * 4 + [URL] * 4
    assert budget.requests == 10 and budget.retries == 7
    assert clock.sleeps == [1, 1, 2, 4, 20, 40, 60]
    assert budget.stats["reasons"] == {"http_503": 1, "http_502": 3, "http_429": 3}
    assert all(response.closed for response in responses)


async def test_partial_body_restarts_same_url_no_metadata_rediscovery(monkeypatch, tmp_path):
    responses = [Response(manifest()), Response(JAR[:30], error=aiohttp.ClientPayloadError()), Response(JAR)]
    session, *_ = transport(monkeypatch, responses)
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert [call[0] for call in session.calls] == [API_URL, MIRROR_URL, MIRROR_URL]


@pytest.mark.parametrize("phase", ["body", "backoff"])
async def test_cancellation_cleans_temp_and_response(monkeypatch, tmp_path, phase):
    entered = asyncio.Event()
    class Stalled(Response):
        async def iter_chunked(self, _):
            yield JAR[:4]
            entered.set()
            await asyncio.Event().wait()
    response = Stalled() if phase == "body" else Response(status=503)
    session, _, budget, _ = transport(monkeypatch, [Response(manifest()), response])
    async def sleep(_):
        entered.set()
        await asyncio.Event().wait()
    budget.sleep = sleep
    target, other = tmp_path / (SHA + ".jar"), tmp_path / ".bridge-other"
    target.write_bytes(b"old")
    other.write_bytes(b"other")
    observed = []
    task = asyncio.create_task(observe_cancellation(loader.ensure_bridge_resource("5.5.93", tmp_path), observed))
    await asyncio.wait_for(entered.wait(), 3)
    task.cancel("explicit bridge cancellation")
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert task.cancelled()
    assert_original_cancellation(observed, caught.value, "explicit bridge cancellation")
    assert response.closed and session.closed and len(session.calls) == 2
    assert target.read_bytes() == b"old" and other.read_bytes() == b"other"
    assert list(tmp_path.glob(".bridge-*")) == [other]
    async with cache._ProcessLock(tmp_path / (SHA + ".lock")):
        pass


async def test_lock_wait_has_no_deadline_and_still_completes(monkeypatch, tmp_path):
    session, _, _, clock = transport(monkeypatch, [Response(manifest()), Response(JAR)])
    lock = cache._async_lock(tmp_path / (SHA + ".jar"))
    async with lock:
        task = asyncio.create_task(loader.ensure_bridge_resource("5.5.93", tmp_path))
        for _ in range(10): await asyncio.sleep(0)
        clock.now = 86400 * 30
        assert not task.done() and len(session.calls) == 1
    assert (await task).content == JAR
    assert len(session.calls) == 2 and not list(tmp_path.glob(".bridge-*"))


async def test_days_after_metadata_and_retry_after_continue(monkeypatch, tmp_path):
    clock = Clock()
    class LateMetadata(Response):
        async def iter_chunked(self, size):
            clock.now = 86400 * 10
            yield self.body
    response = Response(status=503, headers={"Retry-After": "172800"})
    session, *_ = transport(monkeypatch, [LateMetadata(manifest()), response, Response(JAR)], clock=clock)
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert len(session.calls) == 3 and response.closed and clock.sleeps == [172800]


async def test_request_budget_counts_redirects(monkeypatch, tmp_path):
    session, _, budget, _ = transport(monkeypatch, [Response(manifest()), Response(status=302,
        headers={"Location": "https://objects.githubusercontent.com/a"})], max_requests=2)
    with pytest.raises(loader.BridgeResourceError, match="read_request_budget"):
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert len(session.calls) == budget.requests == 2


async def test_no_resources_disk_or_package_fallback(monkeypatch, tmp_path):
    root = tmp_path / "resources"
    root.mkdir()
    (root / "bridges.json").write_text(json.dumps(manifest()))
    (root / FILENAME).write_bytes(JAR)
    session, *_ = transport(monkeypatch, [Response(status=404)])
    assert not hasattr(loader, "load_bridge_resource") and not hasattr(loader, "resources")
    with pytest.raises(loader.BridgeResourceError):
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert len(session.calls) == 1 and not list(tmp_path.glob("*.jar"))


async def test_old_lp_profile_same_package_release(monkeypatch, tmp_path):
    obj = manifest()
    obj["assets"][0]["name"] = FILENAME.replace("5.5.93", "5.5.15")
    obj["assets"][0]["browser_download_url"] = URL.replace("5.5.93", "5.5.15")
    session, *_ = transport(monkeypatch, [Response(obj), Response(JAR)])
    result = await loader.ensure_bridge_resource("5.5.15", tmp_path)
    assert result.filename == "editor-bridge-lp-5.5.15.jar"
    assert [call[0] for call in session.calls] == [API_URL, MIRROR_URL.replace("5.5.93", "5.5.15")]


@pytest.mark.parametrize("status", [401, 404, 500])
async def test_permanent_http_no_retry_no_body_disclosure(monkeypatch, tmp_path, status):
    response = Response(b"signature=secret", status=status)
    session, *_ = transport(monkeypatch, [response])
    with pytest.raises(loader.BridgeResourceError) as error:
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert str(error.value) == "Bridge HTTP response rejected"
    assert response.closed and len(session.calls) == 1


@pytest.mark.parametrize("error", [aiohttp.ClientError("token=secret"), OSError("signature=secret")])
async def test_transport_error_static_without_cause(monkeypatch, tmp_path, error):
    session, *_ = transport(monkeypatch, [error])
    with pytest.raises(loader.BridgeResourceError) as caught:
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert "secret" not in str(caught.value) and caught.value.__cause__ is None
    assert caught.value.__suppress_context__ and len(session.calls) == 1


async def test_days_before_publish_do_not_abort(monkeypatch, tmp_path):
    clock = Clock()
    session, *_ = transport(monkeypatch, [Response(manifest()), Response(JAR)], clock=clock)
    target = tmp_path / (SHA + ".jar")
    target.write_bytes(b"old")
    validator = loader._validate_jar
    def late_validation(raw):
        validator(raw)
        clock.now = 86400 * 365
    monkeypatch.setattr(loader, "_validate_jar", late_validation)
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert target.read_bytes() == JAR and not list(tmp_path.glob(".bridge-*"))
    assert len(session.calls) == 2


@pytest.mark.parametrize("process", [False, True])
async def test_cancel_lock_wait_preserves_old_and_releases_handles(monkeypatch, tmp_path, process):
    session, _, _, clock = transport(monkeypatch, [Response(manifest())])
    target = tmp_path / (SHA + ".jar")
    target.write_bytes(b"OLD")
    lock = cache._ProcessLock(tmp_path / (SHA + ".lock")) if process else cache._async_lock(target)
    observed = []
    async with lock:
        task = asyncio.create_task(observe_cancellation(loader.ensure_bridge_resource("5.5.93", tmp_path), observed))
        for _ in range(10): await asyncio.sleep(0)
        clock.now = 86400 * 30
        assert not task.done() and len(session.calls) == 1
        task.cancel("lock wait cancelled")
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert task.cancelled()
        assert_original_cancellation(observed, caught.value, "lock wait cancelled")
    assert session.closed and target.read_bytes() == b"OLD" and not list(tmp_path.glob(".bridge-*"))
    async with cache._ProcessLock(tmp_path / (SHA + ".lock")): pass


async def test_linked_cache_directory_rejected(monkeypatch, tmp_path):
    actual, linked = tmp_path / "actual", tmp_path / "linked"
    actual.mkdir()
    try:
        linked.symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip("Local OS cannot create symlinks")
    session, *_ = transport(monkeypatch, [Response(manifest())])
    with pytest.raises(loader.BridgeResourceError, match="cache"):
        await loader.ensure_bridge_resource("5.5.93", linked / "new")
    assert not list(actual.iterdir()) and len(session.calls) == 1


# Two real OS processes import only the source standalone package, bypassing the
# plugin/root initializer. Scripted sessions never open sockets or run a JVM.
_CHILD = r'''
import asyncio, importlib.util, pathlib, sys, types
source, root = map(pathlib.Path, sys.argv[1:3])
package = types.ModuleType("nonebot_plugin_onebot_luckperms")
package.__path__ = [str(source / package.__name__)]
sys.modules[package.__name__] = package
standalone = types.ModuleType(package.__name__ + ".standalone")
standalone.__path__ = [str(source / package.__name__ / "standalone")]
sys.modules[standalone.__name__] = standalone
spec = importlib.util.spec_from_file_location("bridge_fixture", source / "tests/test_bridge_release_download.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
loader = fixture.loader
loader.metadata.version = lambda _: "0.2.0"
class LocalSession(fixture.Session):
    async def get(self, url, **kwargs):
        if "/releases/tags/" in url:
            return fixture.Response(fixture.manifest())
        with (root / "downloads").open("ab") as file:
            file.write(b"download\n")
        await asyncio.sleep(0.15)
        return fixture.Response(fixture.JAR)
fixture.aiohttp.ClientSession = lambda **kwargs: LocalSession([])
asyncio.run(loader.ensure_bridge_resource("5.5.93", root))
'''


async def test_two_independent_processes_one_asset_download(tmp_path):
    source = Path(__file__).resolve().parents[1]
    processes, streams = [], []
    try:
        for index in range(2):
            stream = (tmp_path / f"child-{index}.stderr").open("wb")
            streams.append(stream)
            processes.append(subprocess.Popen([sys.executable, "-c", _CHILD, str(source), str(tmp_path)],
                stdout=subprocess.DEVNULL, stderr=stream))
        exits = await asyncio.gather(*(asyncio.to_thread(p.wait, 10) for p in processes))
        assert exits == [0, 0], [(tmp_path / f"child-{i}.stderr").read_text(errors="replace")[-8192:] for i in range(2)]
        assert (tmp_path / "downloads").read_bytes() == b"download\n"
        assert (tmp_path / (SHA + ".jar")).read_bytes() == JAR
        assert not list(tmp_path.glob(".bridge-*"))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        for stream in streams:
            stream.close()


def local_descriptor(path, *, sha=SHA, size=len(JAR)):
    return loader.LocalBridge(path, sha, size)


@pytest.mark.parametrize("filename", [FILENAME, FILENAME.replace("editor-bridge-lp-", "editor-bridge-1.0.0-lp-")])
async def test_local_valid_zero_network_or_package_io(monkeypatch, tmp_path, filename):
    local = tmp_path / filename
    local.write_bytes(JAR)
    def forbidden(*args, **kwargs):
        pytest.fail("verified explicit local must not consult network/package metadata")
    monkeypatch.setattr(loader.metadata, "version", forbidden)
    monkeypatch.setattr(aiohttp, "ClientSession", forbidden)
    monkeypatch.setenv("GH_TOKEN", "invalid\ncredential")
    result = await loader.ensure_bridge_resource("5.5.93", tmp_path / "uncreated", local=local_descriptor(local))
    assert result == loader.BridgeResource(FILENAME, SHA, JAR)
    assert not (tmp_path / "uncreated").exists()


async def test_local_absent_same_release_two_gets(monkeypatch, tmp_path):
    session, *_ = transport(monkeypatch, [Response(manifest()), Response(JAR)])
    descriptor = local_descriptor(tmp_path / "build" / FILENAME)
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path / "cache", local=descriptor)).content == JAR
    assert [call[0] for call in session.calls] == [API_URL, MIRROR_URL]
    assert (tmp_path / "cache" / (SHA + ".jar")).read_bytes() == JAR
    assert not descriptor.path.exists()


@pytest.mark.parametrize("case", ["type", "path_type", "filename", "sha_upper", "sha_length", "size_bool", "size_float", "size_zero", "size_big"])
async def test_local_descriptor_invalid_before_any_io(monkeypatch, tmp_path, case):
    descriptor = local_descriptor(tmp_path / FILENAME)
    values = {"path": descriptor.path, "sha256": descriptor.sha256, "size": descriptor.size}
    if case == "type": descriptor = values
    else:
        field, value = {"path_type": ("path", str(descriptor.path)), "filename": ("path", tmp_path / "wrong.jar"),
            "sha_upper": ("sha256", "A" * 64), "sha_length": ("sha256", "a" * 63),
            "size_bool": ("size", True), "size_float": ("size", 1.0), "size_zero": ("size", 0),
            "size_big": ("size", 8 * 1024 * 1024 + 1)}[case]
        values[field] = value
        descriptor = loader.LocalBridge(**values)
    def forbidden(*args, **kwargs):
        pytest.fail("descriptor validation must precede I/O")
    monkeypatch.setattr(loader.metadata, "version", forbidden)
    monkeypatch.setattr(aiohttp, "ClientSession", forbidden)
    monkeypatch.setattr(Path, "lstat", forbidden)
    with pytest.raises(loader.BridgeResourceError, match="descriptor"):
        await loader.ensure_bridge_resource("5.5.93", tmp_path, local=descriptor)


@pytest.mark.parametrize("case", ["hash", "size", "jar", "directory", "io"])
async def test_present_local_invalid_never_falls_back(monkeypatch, tmp_path, case):
    path = tmp_path / FILENAME
    body = jar_bytes("engine.jar") if case == "jar" else JAR
    if case == "directory": path.mkdir()
    else: path.write_bytes(body)
    descriptor = local_descriptor(path, sha=hashlib.sha256(body).hexdigest(), size=len(body))
    if case == "hash": descriptor = local_descriptor(path, sha="0" * 64)
    if case == "size": descriptor = local_descriptor(path, size=len(body) + 1)
    if case == "io":
        def broken(*args, **kwargs): raise OSError("secret-local-path")
        monkeypatch.setattr(cache, "_regular_open", broken)
    session, *_ = transport(monkeypatch, [])
    with pytest.raises(loader.BridgeResourceError) as error:
        await loader.ensure_bridge_resource("5.5.93", tmp_path / "cache", local=descriptor)
    assert "secret-local-path" not in str(error.value)
    assert session.calls == [] and not (tmp_path / "cache").exists()


async def test_linked_local_fails_closed(monkeypatch, tmp_path):
    actual, linked = tmp_path / "actual.jar", tmp_path / FILENAME
    actual.write_bytes(JAR)
    try: linked.symlink_to(actual)
    except OSError: pytest.skip("Local OS cannot create symlinks")
    session, *_ = transport(monkeypatch, [])
    with pytest.raises(loader.BridgeResourceError):
        await loader.ensure_bridge_resource("5.5.93", tmp_path, local=local_descriptor(linked))
    assert session.calls == []


@pytest.mark.parametrize("mismatch", ["hash", "size"])
async def test_missing_local_source_mismatch_preserves_cache(monkeypatch, tmp_path, mismatch):
    target = tmp_path / (SHA + ".jar")
    target.write_bytes(b"OLD")
    descriptor = local_descriptor(tmp_path / FILENAME,
        sha="0" * 64 if mismatch == "hash" else SHA,
        size=len(JAR) + 1 if mismatch == "size" else len(JAR))
    session, *_ = transport(monkeypatch, [Response(manifest())])
    with pytest.raises(loader.BridgeResourceError, match="expected local source"):
        await loader.ensure_bridge_resource("5.5.93", tmp_path, local=descriptor)
    assert [call[0] for call in session.calls] == [API_URL]
    assert target.read_bytes() == b"OLD" and not list(tmp_path.glob(".bridge-*"))


async def test_local_cancel_closes_retained_file_no_network(monkeypatch, tmp_path):
    path = tmp_path / FILENAME
    path.write_bytes(JAR)
    entered, closed = asyncio.Event(), asyncio.Event()
    opener = cache._regular_open
    class Retained:
        def __enter__(self):
            self.file = opener(path)
            self.file.__enter__()
            return self
        def fileno(self): return self.file.fileno()
        def read(self, size):
            chunk = self.file.read(size)
            asyncio.current_task().cancel()
            entered.set()
            return chunk
        def __exit__(self, *args):
            self.file.__exit__(*args)
            closed.set()
    monkeypatch.setattr(cache, "_regular_open", lambda _: Retained())
    session, *_ = transport(monkeypatch, [])
    with pytest.raises(asyncio.CancelledError):
        await loader.ensure_bridge_resource("5.5.93", tmp_path, local=local_descriptor(path))
    assert entered.is_set() and closed.is_set() and session.calls == []


async def test_api_token_read_once_only_fixed_metadata_not_assets(monkeypatch, tmp_path):
    token = "gh-secret-do-not-echo"
    monkeypatch.setenv("GH_TOKEN", token)
    monkeypatch.setenv("GITHUB_TOKEN", "wrong-alias")
    requests = [Response(status=403), Response(manifest()),
                Response(status=302, headers={"Location": "https://objects.githubusercontent.com/blob"}), Response(JAR)]
    session, options, budget, clock = transport(monkeypatch, requests)
    getter, reads = os.environ.get, []
    def read_once(key, *args):
        if key in {"GH_TOKEN", "GITHUB_TOKEN"}: reads.append(key)
        return getter(key, *args)
    monkeypatch.setattr(os.environ, "get", read_once)
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert reads == ["GH_TOKEN"] and clock.sleeps == [20]
    assert [call[0] for call in session.calls] == [API_URL, API_URL, MIRROR_URL, "https://objects.githubusercontent.com/blob"]
    assert all(call[1]["headers"].get("Authorization") == "Bearer " + token for call in session.calls[:2])
    assert all("Authorization" not in call[1]["headers"] for call in session.calls[2:])
    assert all(isinstance(option["cookie_jar"], aiohttp.DummyCookieJar) for option in options)
    assert token not in str(budget.stats)


@pytest.mark.parametrize("token", ["token\rsecret", "token\nsecret", "non-ascii-秘密", "x" * 8193, "tab\tsecret", "\x7f"])
async def test_invalid_gh_token_fail_closed_without_disclosure(monkeypatch, tmp_path, token):
    monkeypatch.setenv("GH_TOKEN", token)
    session, *_ = transport(monkeypatch, [])
    with pytest.raises(loader.BridgeResourceError) as error:
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert str(error.value) == "GitHub API credential is invalid" and session.calls == []
    assert error.value.__cause__ is None


@pytest.mark.parametrize("token", ["", "x" * 8192])
async def test_empty_and_maximum_gh_token(monkeypatch, tmp_path, token):
    monkeypatch.setenv("GH_TOKEN", token)
    session, *_ = transport(monkeypatch, [Response(manifest()), Response(JAR)])
    await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert session.calls[0][1]["headers"].get("Authorization") == ("Bearer " + token if token else None)
    assert "Authorization" not in session.calls[1][1]["headers"]


async def test_api_path_strict_before_request():
    session, clock = Session([]), Clock()
    with pytest.raises(loader.BridgeResourceError, match="API path"):
        await loader._response(session, API_URL + "/extra", clock.budget().operation(), asset=False, token="secret")
    assert session.calls == []


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("success", [False, True])
async def test_metadata_fixed_rate_limit_schedule_four_attempts(monkeypatch, tmp_path, status, success):
    responses = [Response(status=status) for _ in range(3)]
    responses += [Response(manifest()), Response(JAR)] if success else [Response(status=status)]
    session, _, budget, clock = transport(monkeypatch, responses)
    if success:
        assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
        assert len(session.calls) == 5
    else:
        with pytest.raises(loader.BridgeResourceError, match="read_attempt_budget"):
            await loader.ensure_bridge_resource("5.5.93", tmp_path)
        assert len(session.calls) == 4 and not list(tmp_path.glob("*.jar"))
    assert [call[0] for call in session.calls[:4]] == [API_URL] * 4
    assert clock.sleeps == [20, 40, 60] and sum(clock.sleeps) == 120
    assert budget.stats["reasons"] == {f"http_{status}": 3}
    assert all(response.closed for response in responses)


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("after,expected,error", [("3", [20], None), ("30", [30], None),
    ("240", [240], None), ("172800", [172800], None), (None, [20], None),
    ("invalid", [], "read_retry_after_invalid")])
async def test_rate_limit_retry_after_has_no_elapsed_cap(monkeypatch, tmp_path, status, after, expected, error):
    headers = {} if after is None else {"Retry-After": after}
    response = Response(status=status, headers=headers)
    session, _, _, clock = transport(monkeypatch, [response, Response(manifest()), Response(JAR)])
    if error:
        with pytest.raises(loader.BridgeResourceError, match=error):
            await loader.ensure_bridge_resource("5.5.93", tmp_path)
        assert len(session.calls) == 1
    else:
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
        assert len(session.calls) == 3
    assert clock.sleeps == expected and response.closed


@pytest.mark.parametrize("phase", ["metadata", "asset"])
async def test_rate_limit_cancel_preserves_old_cache(monkeypatch, tmp_path, phase):
    entered = asyncio.Event()
    response = Response(status=403)
    responses = [response] if phase == "metadata" else [Response(manifest()), response]
    session, _, budget, _ = transport(monkeypatch, responses)
    async def sleep(delay):
        assert delay == 20 and response.closed
        entered.set()
        await asyncio.Event().wait()
    budget.sleep = sleep
    target = tmp_path / (SHA + ".jar")
    target.write_bytes(b"OLD")
    task = asyncio.create_task(loader.ensure_bridge_resource("5.5.93", tmp_path))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert session.closed and response.closed and target.read_bytes() == b"OLD"
    assert not list(tmp_path.glob(".bridge-*"))


def test_loader_import_is_stdlib_only():
    source = Path(loader.__file__)
    script = r'''
import importlib.util, pathlib, sys
source = pathlib.Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("_independent_bridge_loader", source)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
assert "nonebot" not in sys.modules and "aiohttp" not in sys.modules
assert module.LocalBridge(pathlib.Path("bridge.jar"), "a" * 64, 1).size == 1
'''
    result = subprocess.run([sys.executable, "-I", "-c", script, str(source)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10)
    assert result.returncode == 0, result.stderr.decode(errors="replace")


async def test_api_token_read_once_even_session_open_retries(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_TOKEN", "original-secret")
    session = Session([Response(manifest()), Response(JAR)])
    class FailingSession(Session):
        async def __aenter__(self):
            os.environ["GH_TOKEN"] = "changed-secret"
            raise aiohttp.ServerDisconnectedError()
    sessions = [FailingSession([]), session]
    monkeypatch.setattr(aiohttp, "ClientSession", lambda **kwargs: sessions.pop(0))
    budget = Clock().budget(timeout=None, rate_limit_delays=(20, 40, 60))
    monkeypatch.setattr(loader, "_budget", lambda: budget)
    getter, reads = os.environ.get, []
    def read_once(key, *args):
        if key in {"GH_TOKEN", "GITHUB_TOKEN"}: reads.append(key)
        return getter(key, *args)
    monkeypatch.setattr(os.environ, "get", read_once)
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert reads == ["GH_TOKEN"] and budget.retries == 1
    assert session.calls[0][1]["headers"]["Authorization"] == "Bearer original-secret"
    assert "Authorization" not in session.calls[1][1]["headers"]


@pytest.mark.parametrize("bad", [Response(status=404), Response(b"<html>blocked</html>"),
    Response(b"x" * len(JAR)), Response(JAR + b"overflow"), Response(JAR, length=8 * 1024 * 1024 + 1),
    aiohttp.ClientSSLError(None, OSError("certificate-secret"))],
    ids=["unavailable", "html", "wrong_hash", "stream_oversized", "declared_oversized", "certificate"])
async def test_mirror_invalid_remote_falls_back_same_trusted_asset(monkeypatch, tmp_path, bad):
    target, other = tmp_path / (SHA + ".jar"), tmp_path / ".bridge-other"
    target.write_bytes(b"OLD")
    other.write_bytes(b"other")
    session, _, budget, _ = transport(monkeypatch, [Response(manifest()), bad, Response(JAR)])
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert [c[0] for c in session.calls] == [API_URL, MIRROR_URL, URL]
    assert budget.requests == 3 and budget.retries == 0
    assert target.read_bytes() == JAR and list(tmp_path.glob(".bridge-*")) == [other]
    if isinstance(bad, Response): assert bad.closed


async def test_mirror_wrapped_redirect_two_exact_domains_never_restores_auth(monkeypatch, tmp_path):
    monkeypatch.setenv("GH_TOKEN", "secret-only-api")
    redirects = [Response(status=301, headers={"Location": COM_MIRROR_URL}),
                 Response(status=307, headers={"Location": MIRROR_URL}),
                 Response(status=302, headers={"Location": URL})]
    session, _, budget, _ = transport(monkeypatch, [Response(manifest()), *redirects, Response(JAR)])
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert [c[0] for c in session.calls] == [API_URL, MIRROR_URL, COM_MIRROR_URL, MIRROR_URL, URL]
    assert budget.requests == 5 and session.calls[0][1]["headers"]["Authorization"] == "Bearer secret-only-api"
    assert all("Authorization" not in kwargs["headers"] and "Cookie" not in kwargs["headers"]
               and kwargs["headers"]["Accept-Encoding"] == "identity" for _, kwargs in session.calls[1:])
    assert all(response.closed for response in redirects)


@pytest.mark.parametrize("location", ["https://sub.gh-proxy.org/" + URL,
    "https://gh-proxy.org.evil.invalid/" + URL, "http://gh-proxy.org/" + URL,
    "https://user@gh-proxy.org/" + URL, "https://gh-proxy.org:443/" + URL,
    MIRROR_URL + "#", MIRROR_URL + "?token=secret", MIRROR_URL + "\n",
    COM_MIRROR_URL.replace(TAG, "v0.2.1"), "https://gh-proxy.com/https://api.github.com/repos/x/y",
    "https://gh-proxy.com/", "//gh-proxy.com/" + URL, MIRROR_URL + "/../other",
    MIRROR_URL.replace("/releases/", "/releases\\/"), "https://gh-proxy.net/" + URL])
async def test_mirror_redirect_policy_refuses_before_request_then_official(monkeypatch, tmp_path, location):
    monkeypatch.setenv("GH_TOKEN", "secret-only-api")
    redirect = Response(status=302, headers={"Location": location})
    session, *_ = transport(monkeypatch, [Response(manifest()), redirect, Response(JAR)])
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert [c[0] for c in session.calls] == [API_URL, MIRROR_URL, URL] and redirect.closed
    assert all("Authorization" not in kwargs["headers"] and "Cookie" not in kwargs["headers"]
               for _, kwargs in session.calls[1:])


@pytest.mark.parametrize("entry,original", [(COM_MIRROR_URL, URL),
    (MIRROR_URL.replace("gh-proxy.org", "gh-proxy.net"), URL),
    (MIRROR_URL + "?x=secret", URL), (MIRROR_URL, URL.replace(TAG, "v0.2.1")),
    ("https://github.com/other/repo/releases/download/" + TAG + "/" + FILENAME, None),
    ("https://objects.githubusercontent.com/blob", None),
    ("https://gh-proxy.org/" + API_URL, API_URL), (URL + "\n", None),
    (None, None), (URL.replace("5.5.93", "5.5.94"), None)])
async def test_asset_initial_entry_must_be_exact_known_url(entry, original):
    session = Session([])
    with pytest.raises(loader.BridgeResourceError):
        await loader._response(session, entry, Clock().budget().operation(),
                               asset=True, token="never-forward", original=original)
    assert not session.calls


@pytest.mark.parametrize("status", [403, 429, 502])
async def test_mirror_status_exhaustion_own_four_reads_then_official(monkeypatch, tmp_path, status):
    failures = [Response(status=status) for _ in range(4)]
    session, _, budget, clock = transport(monkeypatch, [Response(manifest()), *failures, Response(JAR)])
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert [c[0] for c in session.calls] == [API_URL] + [MIRROR_URL] * 4 + [URL]
    assert clock.sleeps == ([1, 2, 4] if status == 502 else [20, 40, 60])
    assert budget.stats == {"requests": 6, "retries": 3, "reasons": {"http_" + str(status): 3}}
    assert all(response.closed for response in failures)


_RESET_ERRORS = [ConnectionResetError("reset-secret"), aiohttp.ClientConnectionResetError("reset-secret")]
@pytest.mark.parametrize("error", _RESET_ERRORS, ids=["plain", "aiohttp"])
@pytest.mark.parametrize("phase", ["get", "body"])
@pytest.mark.parametrize("official_success", [False, True])
async def test_rst_both_sources_bounded_retry_cleanup(monkeypatch, tmp_path, error, phase, official_success):
    def reset(): return error if phase == "get" else Response(JAR[:20], error=error)
    failures = [reset() for _ in range(4)]
    official = [Response(JAR)] if official_success else [reset() for _ in range(4)]
    session, _, budget, clock = transport(monkeypatch, [Response(manifest()), *failures, *official])
    target, other = tmp_path / (SHA + ".jar"), tmp_path / ".bridge-other"
    target.write_bytes(b"OLD")
    other.write_bytes(b"other")
    if official_success:
        assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
        assert target.read_bytes() == JAR
    else:
        with pytest.raises(loader.BridgeResourceError, match="read_attempt_budget") as caught:
            await loader.ensure_bridge_resource("5.5.93", tmp_path)
        assert "secret" not in str(caught.value) and target.read_bytes() == b"OLD"
    count = 6 if official_success else 9
    retries = 3 if official_success else 6
    assert [c[0] for c in session.calls] == [API_URL] + [MIRROR_URL] * 4 + [URL] * (1 if official_success else 4)
    assert budget.stats == {"requests": count, "retries": retries, "reasons": {"transport": retries}}
    assert clock.sleeps == [1, 2, 4] * (1 if official_success else 2)
    assert session.closed and list(tmp_path.glob(".bridge-*")) == [other]
    assert all(response.closed for response in failures + official if isinstance(response, Response))


async def test_metadata_plain_rst_retries_only_fixed_api(monkeypatch, tmp_path):
    session, _, budget, clock = transport(monkeypatch,
        [ConnectionResetError(), Response(manifest()), Response(JAR)])
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert [c[0] for c in session.calls] == [API_URL, API_URL, MIRROR_URL]
    assert clock.sleeps == [1] and budget.retries == 1


async def test_default_budget_and_public_interface_have_no_timeout():
    assert list(inspect.signature(loader.ensure_bridge_resource).parameters) == ["version", "cache_dir", "local"]
    budget = loader._budget()
    assert budget.deadline is None and budget.remaining == math.inf
    assert budget.max_attempts == 4 and budget.max_requests == 32 and budget.rate_limit_delays == (20, 40, 60)


async def test_oversized_body_remains_bounded_after_days(monkeypatch, tmp_path):
    clock = Clock()
    class LateOversized(Response):
        async def iter_chunked(self, size):
            clock.now = 86400 * 365
            yield b"x" * (8 * 1024 * 1024 + 1)
    response = LateOversized()
    session, *_ = transport(monkeypatch, [Response(manifest()), response, Response(JAR)], clock=clock)
    assert (await loader.ensure_bridge_resource("5.5.93", tmp_path)).content == JAR
    assert response.closed and len(session.calls) == 3 and not list(tmp_path.glob(".bridge-*"))


@pytest.mark.parametrize("phase", ["seek", "truncate", "write"])
async def test_temp_filesystem_reset_never_retries_or_falls_back(monkeypatch, tmp_path, phase):
    session, _, budget, _ = transport(monkeypatch, [Response(manifest()), Response(JAR)])
    target = tmp_path / (SHA + ".jar")
    target.write_bytes(b"OLD")
    opener = os.fdopen
    class BrokenOutput:
        def __init__(self, file): self.file = file
        def __enter__(self): self.file.__enter__(); return self
        def __exit__(self, *args): return self.file.__exit__(*args)
        def __getattr__(self, name):
            if name == phase:
                def broken(*args): raise OSError(errno.EPIPE, "disk-secret")
                return broken
            return getattr(self.file, name)
    monkeypatch.setattr(loader.os, "fdopen", lambda fd, mode, **kwargs:
        BrokenOutput(opener(fd, mode, **kwargs)) if mode == "w+b" else opener(fd, mode, **kwargs))
    with pytest.raises(loader.BridgeResourceError, match="filesystem failure") as caught:
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert caught.value.__cause__ is None and "secret" not in str(caught.value)
    assert [c[0] for c in session.calls] == [API_URL, MIRROR_URL] and budget.retries == 0
    assert target.read_bytes() == b"OLD" and not list(tmp_path.glob(".bridge-*"))


async def test_local_filesystem_reset_does_not_become_transport_retry(monkeypatch, tmp_path):
    path = tmp_path / FILENAME
    path.write_bytes(JAR)
    session, _, budget, _ = transport(monkeypatch, [])
    def broken(*args): raise OSError(errno.EPIPE, "local-secret")
    monkeypatch.setattr(cache, "_regular_open", broken)
    with pytest.raises(loader.BridgeResourceError, match="filesystem failure"):
        await loader.ensure_bridge_resource("5.5.93", tmp_path / "cache", local=local_descriptor(path))
    assert not session.calls and budget.retries == 0 and not (tmp_path / "cache").exists()


async def test_full_chain_32_request_cap_includes_mirror_and_official_redirects(monkeypatch, tmp_path):
    # Metadata uses four requests, mirror uses 16, official has only 12 remaining.
    redirects = lambda: [Response(status=302, headers={"Location": "https://objects.githubusercontent.com/blob"})
                         for _ in range(3)]
    responses = [Response(status=503) for _ in range(3)] + [Response(manifest())]
    for _ in range(4): responses += redirects() + [Response(JAR[:20], error=ConnectionResetError())]
    for _ in range(3): responses += redirects() + [Response(JAR[:20], error=ConnectionResetError())]
    session, _, budget, _ = transport(monkeypatch, responses)
    with pytest.raises(loader.BridgeResourceError, match="read_request_budget"):
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert len(session.calls) == budget.requests == 32 and not session.responses
    assert sum(c[0] == API_URL for c in session.calls) == 4
    assert sum(c[0] == MIRROR_URL for c in session.calls) == 4
    assert sum(c[0] == URL for c in session.calls) == 3
    assert all(response.closed for response in responses) and not list(tmp_path.glob(".bridge-*"))


async def test_cancellation_at_validation_before_publish_never_falls_back(monkeypatch, tmp_path):
    target = tmp_path / (SHA + ".jar")
    target.write_bytes(b"OLD")
    session, *_ = transport(monkeypatch, [Response(manifest()), Response(JAR)])
    validator = loader._validate_jar
    def cancel_at_validation(raw):
        validator(raw)
        asyncio.current_task().cancel("validated but not published")
    monkeypatch.setattr(loader, "_validate_jar", cancel_at_validation)
    observed = []
    original_ensure = loader._ensure
    async def observed_ensure(*args):
        return await observe_cancellation(original_ensure(*args), observed)
    monkeypatch.setattr(loader, "_ensure", observed_ensure)
    with pytest.raises(asyncio.CancelledError) as caught:
        await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert_original_cancellation(observed, caught.value, "validated but not published")
    assert [c[0] for c in session.calls] == [API_URL, MIRROR_URL]
    assert target.read_bytes() == b"OLD" and not list(tmp_path.glob(".bridge-*")) and session.closed


@pytest.mark.parametrize("cancel", [False, True], ids=["clean-close-fails", "body-cancel-close-fails"])
async def test_output_close_failure_never_masks_cancellation_or_falls_back(monkeypatch, tmp_path, cancel):
    body_cancel = asyncio.CancelledError("bodycancel")
    class CancelledBody(Response):
        async def iter_chunked(self, size):
            yield JAR[:20]
            raise body_cancel
    response = CancelledBody() if cancel else Response(JAR)
    session, _, budget, _ = transport(monkeypatch, [Response(manifest()), response])
    target = tmp_path / (SHA + ".jar")
    target.write_bytes(b"OLD")
    opener, closed = os.fdopen, []
    class CloseFails:
        def __init__(self, file): self.file = file
        def __getattr__(self, name): return getattr(self.file, name)
        def close(self):
            self.file.close()
            closed.append(True)
            raise OSError(errno.EPIPE, "close-secret")
    monkeypatch.setattr(loader.os, "fdopen", lambda fd, mode, **kwargs:
        CloseFails(opener(fd, mode, **kwargs)) if mode == "w+b" else opener(fd, mode, **kwargs))
    if cancel:
        observed = []
        original_ensure = loader._ensure
        async def observed_ensure(*args):
            return await observe_cancellation(original_ensure(*args), observed)
        monkeypatch.setattr(loader, "_ensure", observed_ensure)
        with pytest.raises(asyncio.CancelledError) as caught:
            await loader.ensure_bridge_resource("5.5.93", tmp_path)
        assert assert_original_cancellation(observed, caught.value, "bodycancel") is body_cancel
    else:
        with pytest.raises(loader.BridgeResourceError, match="filesystem failure"):
            await loader.ensure_bridge_resource("5.5.93", tmp_path)
    assert closed == [True] and response.closed and session.closed and budget.retries == 0
    assert [c[0] for c in session.calls] == [API_URL, MIRROR_URL]
    assert target.read_bytes() == b"OLD" and not list(tmp_path.glob(".bridge-*"))
