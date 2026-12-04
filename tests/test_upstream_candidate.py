"""Candidate-only fixtures/local HTTP; run without repository NoneBot conftest.

python -B -m pytest --noconftest -p no:cacheprovider tests/test_upstream_candidate.py
No official traffic, runtime startup, Jar download or compatibility pin edits.
"""
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import aiohttp
from aiohttp import web
import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("_test_upstream_probe", ROOT / "scripts/check-upstream.py")
probe = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = probe
SPEC.loader.exec_module(probe)
COMMIT = "a" * 40


def raw(obj):
    return json.dumps(obj, separators=(",", ":")).encode()


def sha(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def fixture(version="5.5.93"):
    config = raw({"architecture": "amd64", "os": "linux", "config": {"Labels": {
        "org.opencontainers.image.revision": COMMIT}}})
    child = raw({"schemaVersion": 2, "mediaType": sorted(probe.MANIFEST_TYPES)[0],
                 "config": {"mediaType": sorted(probe.CONFIG_TYPES)[0], "digest": sha(config), "size": len(config)},
                 "layers": [{"digest": "sha256:" + "f" * 64, "size": 64000000}]})
    index = raw({"schemaVersion": 2, "mediaType": sorted(probe.INDEX_TYPES)[0], "manifests": [{
        "mediaType": sorted(probe.MANIFEST_TYPES)[0], "digest": sha(child), "size": len(child),
        "platform": {"os": "linux", "architecture": "amd64"}}]})
    metadata = raw({"version": version, "downloads": {
        "bukkit": "https://download.luckperms.net/1680/bukkit/loader/LuckPerms-Bukkit-" + version + ".jar"},
        "changeLog": [{"version": version, "commit": COMMIT, "title": "untrusted prose; never execute"}]})
    return {
        probe.METADATA_URL: (metadata, None),
        probe.TOKEN_URL: (raw({"token": "secret.token.fixture"}), None),
        probe.REGISTRY_URL + "/manifests/v" + version: (index, sha(index)),
        probe.REGISTRY_URL + "/manifests/" + sha(child): (child, sha(child)),
        probe.REGISTRY_URL + "/blobs/" + sha(config): (config, None),
    }


class Fixtures:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.responses[url]
        if isinstance(value, Exception):
            raise value
        return value


def known(digest):
    return {"5.5.93": SimpleNamespace(standalone=SimpleNamespace(
        repository="luckperms/luckperms", index_digest=digest))}


def run(responses, pins=None):
    transport = Fixtures(responses)
    index = responses[probe.REGISTRY_URL + "/manifests/v" + json.loads(responses[probe.METADATA_URL][0])["version"]][1]
    report = asyncio.run(probe.probe(transport, "5.5.93", known(index) if pins is None else pins))
    return report, transport


def test_same_version_digest_matched_not_compatibility_approval():
    responses = fixture()
    report, transport = run(responses)
    assert report["status"] == "MATCHED" and probe.EXIT_CODES[report["status"]] == 0
    assert report["revision"] == COMMIT and report["digest_verified"]
    assert not report["requires_review"] and not report["compatibility_approved"]
    assert not report["standalone_in_download_list"]
    assert len(transport.calls) == 5
    assert not any(".jar" in url or "/layers/" in url for url, _ in transport.calls)
    assert transport.calls[-1][1]["blob"] is True
    output = json.dumps(report)
    for forbidden in ("secret", "Authorization", "https://", "title", "headers"):
        assert forbidden not in output


@pytest.mark.parametrize("version,reason", [("5.5.94", "newer_unknown_requires_review"),
                                             ("5.6.0", "newer_unknown_requires_review"),
                                             ("5.5.92", "older_unknown_requires_review")])
def test_unknown_requires_review_never_approved(version, reason):
    report, _ = run(fixture(version), known("sha256:" + "0" * 64))
    assert report["status"] == "NEEDS_ADAPTATION"
    assert probe.EXIT_CODES[report["status"]] == 3
    assert report["reason"] == reason and report["requires_review"]
    assert not report["compatibility_approved"]


def test_known_tag_digest_drift_nonzero():
    report, _ = run(fixture(), known("sha256:" + "0" * 64))
    assert report["status"] == "UNVERIFIED_DIGEST" and probe.EXIT_CODES[report["status"]] == 1
    assert report["reason"] == "known_version_tag_digest_drift"


@pytest.mark.parametrize("version", ["v5.5.94", "5.5.094", "5.5", "5.5.94-SNAPSHOT", "release-5.5.94", "5.5.94\n", " 5.5.94", "5.5.94.1", True, 55594, None])
def test_semver_is_exact_not_substring(version):
    with pytest.raises(probe.ProbeError):
        probe.semver(version)


@pytest.mark.parametrize("change", ["token_invalid", "bad_json", "duplicate_json", "bad_digest", "wrong_raw_digest", "bad_config_digest", "missing_revision", "wrong_revision", "bad_size", "multiple_amd64", "external_descriptor", "network"])
def test_fail_closed_malformed_or_network(change):
    responses = fixture()
    index_url = probe.REGISTRY_URL + "/manifests/v5.5.93"
    config_url = next(url for url in responses if "/blobs/" in url)
    if change == "token_invalid":
        responses[probe.TOKEN_URL] = (raw({"token": "secret\r\nAuthorization: leak"}), None)
    elif change == "bad_json":
        responses[probe.TOKEN_URL] = (b"{", None)
    elif change == "duplicate_json":
        responses[probe.TOKEN_URL] = (b'{"token":"one","token":"two"}', None)
    elif change == "bad_digest":
        responses[index_url] = (responses[index_url][0], "sha256:bad")
    elif change == "wrong_raw_digest":
        responses[index_url] = (responses[index_url][0] + b" ", responses[index_url][1])
    elif change == "bad_config_digest":
        responses[config_url] = (responses[config_url][0] + b" ", None)
    elif change in {"missing_revision", "wrong_revision"}:
        obj = json.loads(responses[config_url][0])
        obj["config"]["Labels"] = {} if change == "missing_revision" else {"org.opencontainers.image.revision": "b" * 40}
        rebuild_config(responses, obj)
    elif change in {"bad_size", "multiple_amd64", "external_descriptor"}:
        obj = json.loads(responses[index_url][0])
        if change == "bad_size":
            obj["manifests"][0]["size"] = True
        elif change == "multiple_amd64":
            obj["manifests"].append(obj["manifests"][0])
        else:
            obj["manifests"][0]["urls"] = ["https://evil.invalid/config"]
        payload = raw(obj)
        responses[index_url] = (payload, sha(payload))
    elif change == "network":
        responses[probe.TOKEN_URL] = aiohttp.ClientError("secret signed URL must not leak")
    transport = Fixtures(responses)
    report = asyncio.run(probe.probe(transport, "5.5.93", known("sha256:" + "0" * 64)))
    assert report["status"] == "INFRA_FAILURE" and probe.EXIT_CODES[report["status"]] == 2
    assert report["requires_review"] and not report["compatibility_approved"]
    assert "secret" not in json.dumps(report)
    assert len(transport.calls) <= 5  # Never retry.


def rebuild_config(responses, obj):
    config_url = next(url for url in responses if "/blobs/" in url)
    child_url = next(url for url in responses if "/manifests/sha256:" in url)
    config = raw(obj)
    child_obj = json.loads(responses[child_url][0])
    child_obj["config"].update(digest=sha(config), size=len(config))
    child = raw(child_obj)
    index_url = probe.REGISTRY_URL + "/manifests/v5.5.93"
    index_obj = json.loads(responses[index_url][0])
    index_obj["manifests"][0].update(digest=sha(child), size=len(child))
    index = raw(index_obj)
    responses.pop(config_url)
    responses.pop(child_url)
    responses[probe.REGISTRY_URL + "/blobs/" + sha(config)] = (config, None)
    responses[probe.REGISTRY_URL + "/manifests/" + sha(child)] = (child, sha(child))
    responses[index_url] = (index, sha(index))


@pytest.mark.parametrize("url", ["http://download.luckperms.net/x.jar", "https://download.luckperms.net.evil/x.jar", "https://user@download.luckperms.net/x.jar", "https://download.luckperms.net/x.jar?secret=1"])
def test_download_list_is_official_data_never_url_input(url):
    obj = json.loads(fixture()[probe.METADATA_URL][0])
    obj["downloads"]["bukkit"] = url
    with pytest.raises(probe.ProbeError):
        probe.metadata_candidate(raw(obj))


@pytest.mark.parametrize("url", ["http://ghcr.io/x", "https://ghcr.io.evil/x", "https://user:secret@ghcr.io/x", "https://ghcr.io:444/x", "https://evil.invalid/x", "https://ghcr.io/x#fragment"])
def test_transport_rejects_unapproved_targets(url):
    with pytest.raises(probe.ProbeError):
        probe._url_host(url, {"ghcr.io"})


def test_offline_fixed_source_load_has_no_nonebot_or_file_mutation(tmp_path, monkeypatch):
    before = (ROOT / "nonebot_plugin_onebot_luckperms/standalone/versions.py").read_bytes()
    monkeypatch.chdir(tmp_path)
    before_modules = set(sys.modules)
    latest, versions = probe.load_versions()
    assert latest == "5.5.93" and latest in versions
    assert not any(name.startswith("nonebot") for name in set(sys.modules) - before_modules)
    assert not list(tmp_path.iterdir())
    assert before == (ROOT / "nonebot_plugin_onebot_luckperms/standalone/versions.py").read_bytes()
    assert "_oblp_upstream_reviewed_versions" not in sys.modules


@pytest.mark.parametrize("status", list(probe.EXIT_CODES))
def test_cli_always_safe_artifact_and_exit(tmp_path, monkeypatch, capsys, status):
    async def fake(*args):
        return probe.result(status, reason="fixture", version="5.5.94", revision=COMMIT, digest="sha256:" + "0" * 64)
    monkeypatch.setattr(probe, "official_probe", fake)
    output = tmp_path / "candidate.json"
    assert probe.main(["--output", str(output)]) == probe.EXIT_CODES[status]
    assert json.loads(output.read_text()) == json.loads(capsys.readouterr().out)


def test_cli_local_failure_still_emits_artifact(tmp_path, monkeypatch):
    def fail():
        raise RuntimeError("secret headers signed url")
    monkeypatch.setattr(probe, "load_versions", fail)
    output = tmp_path / "candidate.json"
    assert probe.main(["--output", str(output)]) == 2
    assert json.loads(output.read_text())["reason"] == "local_failure"
    assert "secret" not in output.read_text()


class LocalSession:
    """Only tests rewrite validated fixed HTTPS targets onto a local fixture."""
    def __init__(self, session, base):
        self.session, self.base, self.calls = session, base, []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs.copy()))
        assert kwargs.pop("ssl") is True
        from urllib.parse import urlsplit
        target = urlsplit(url)
        return self.session.get(self.base + target.path, **kwargs)


async def local_case(mode):
    seen = []
    async def handler(request):
        seen.append((request.path, request.headers.get("Authorization")))
        if request.path == "/start":
            location = "https://pkg-containers.githubusercontent.com/storage?signature=secret" if mode == "redirect" else "https://evil.invalid/leak"
            return web.Response(status=307, headers={"Location": location})
        if request.path == "/storage":
            return web.Response(status=307, headers={"Location": "https://ghcr.io/final"})
        if mode == "status":
            return web.Response(status=503, text="secret")
        if mode == "length":
            return web.Response(body=b"x" * 1024)
        if mode == "chunked":
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(b"x" * 1024)
            await response.write_eof()
            return response
        if mode == "encoding":
            return web.Response(body=b"secret", headers={"Content-Encoding": "gzip"})
        return web.Response(body=b"{}")
    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with aiohttp.ClientSession(trust_env=False, auto_decompress=False) as session:
            local = LocalSession(session, f"http://127.0.0.1:{port}")
            async def no_wait(_):
                pass
            wire = probe.Transport(local, budget=probe.ReadRetryBudgetAsync(sleep=no_wait, rng=lambda: 0))
            if mode == "redirect":
                payload, _ = await wire.get("https://ghcr.io/start", token="test-token", blob=True)
                assert payload == b"{}"
                assert seen == [("/start", "Bearer test-token"), ("/storage", None), ("/final", None)]
                assert all(not kwargs["allow_redirects"] for _, kwargs in local.calls)
            else:
                with pytest.raises(probe.ProbeError):
                    await wire.get("https://ghcr.io/start" if mode == "evil" else "https://ghcr.io/final",
                                   token="test-token", blob=True, limit=16)
                assert len(seen) == (4 if mode == "status" else 1)
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("mode", ["redirect", "evil", "status", "length", "chunked", "encoding"])
def test_real_local_http_redirect_bounds_no_auth_leak(mode):
    asyncio.run(local_case(mode))


def test_pure_probe_does_not_mutate_repository_or_private_cwd(tmp_path, monkeypatch):
    paths = [ROOT / "scripts/check-upstream.py", ROOT / "tests/test_upstream_candidate.py",
             ROOT / ".github/workflows/upstream-candidate.yml",
             ROOT / "nonebot_plugin_onebot_luckperms/standalone/versions.py"]
    before = {path: path.read_bytes() for path in paths}
    monkeypatch.chdir(tmp_path)
    run(fixture("5.5.94"), known("sha256:" + "0" * 64))
    assert not list(tmp_path.iterdir())
    assert before == {path: path.read_bytes() for path in paths}


def test_official_session_security_settings(monkeypatch):
    settings = {}
    class Session:
        def __init__(self, **kwargs):
            settings.update(kwargs)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return None
    async def fake(*args):
        return probe.result()
    monkeypatch.setattr(probe.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(probe, "probe", fake)
    asyncio.run(probe.official_probe("5.5.93", {}))
    assert settings["trust_env"] is False and settings["auto_decompress"] is False
    assert settings["timeout"].total == 30 and settings["timeout"].connect == 10
    assert isinstance(settings["cookie_jar"], aiohttp.DummyCookieJar)


def test_workflow_schedule_only_immutable_checkout_and_artifact_always():
    text = (ROOT / ".github/workflows/upstream-candidate.yml").read_text()
    assert "schedule:" in text and "workflow_dispatch:" in text
    assert "push:" not in text and "pull_request" not in text
    assert "ref: ${{ github.sha }}" in text
    assert "if: always()" in text and "contents: read" in text
    assert "env -i" in text and "--output" in text
    for line in text.splitlines():
        if "uses: actions/" in line:
            import re
            assert re.search(r"@[0-9a-f]{40}\b", line)
