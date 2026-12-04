"""Exercise the real release gate with bounded, credential-free API fixtures.

Historical push-run/job pagination fixtures intentionally no longer apply:
current-run reusable CI and success/cancellation gates are workflow contracts,
not a previous run's green label. Tag and provenance failures remain covered.
"""
import copy
import importlib.util
import json
from pathlib import Path
import urllib.error
import urllib.request

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("release_gate", ROOT / "scripts/release-gate.py")
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)
SHA = "a" * 40
OTHER = "b" * 40
HEAD = "c" * 40
REPO = "owner/project"
TOKEN = "test-only-secret-do-not-print"
BASE = "https://api.github.com/repos/" + REPO


def environment(tmp_path):
    return {"GH_TOKEN": TOKEN, "REPOSITORY": REPO, "EXPECTED_SHA": SHA,
            "WORKFLOW_SHA": HEAD, "EVENT_NAME": "workflow_dispatch",
            "WORKFLOW_REF": "refs/heads/master", "REQUESTED_TAG": "v0.2.0",
            "REQUESTED_TARGET": "PYPI", "GITHUB_OUTPUT": str(tmp_path / "output")}


class Response:
    """A realistic response: read(size) is required, never an unlimited read."""
    def __init__(self, value, *, url, headers=None, status=200, raw=None):
        self.body = json.dumps(value).encode() if raw is None else raw
        self.headers = {} if headers is None else headers
        self.status = status
        self.url = url
        self.read_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def geturl(self):
        return self.url

    def read(self, size):
        assert 0 < size <= gate.MAX_METADATA_BYTES + 1
        self.read_sizes.append(size)
        return self.body[:size]


class APIFixture:
    def __init__(self):
        self.routes = {
            "": {"full_name": REPO, "default_branch": "master"},
            "/git/ref/heads/master": {"ref": "refs/heads/master", "object": {"type": "commit", "sha": HEAD}},
            "/git/ref/tags/v0.2.0": {"ref": "refs/tags/v0.2.0", "object": {"type": "commit", "sha": SHA}},
        }
        self.calls = []
        self.responses = []
        self.sequences = {}
        self.response_changes = {}

    def open(self, request, timeout):
        assert timeout == 30
        assert request.get_method() == "GET"  # No release/publication API side effects.
        assert request.get_header("Authorization") == "Bearer " + TOKEN
        assert request.get_header("Accept") == "application/vnd.github+json"
        assert request.get_header("X-github-api-version") == "2022-11-28"
        assert request.full_url.startswith(BASE)
        path = request.full_url[len(BASE):]
        assert path == "" or path.startswith("/")
        assert not path.startswith("/actions/")  # No historical run/artifact authorization.
        self.calls.append(path)
        sequence = self.sequences.get(path)
        if sequence:
            value = sequence.pop(0)
        elif path in self.routes:
            value = self.routes[path]
        else:
            raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, None)
        if isinstance(value, Exception):
            raise value
        response = Response(value, **dict({"url": request.full_url}, **self.response_changes.get(path, {})))
        self.responses.append(response)
        return response

    def annotate(self, depth):
        ids = [f"{index + 1:040x}" for index in range(depth)]
        self.routes["/git/ref/tags/v0.2.0"]["object"] = {"type": "tag", "sha": ids[0]}
        for index, sha in enumerate(ids):
            obj = {"type": "tag", "sha": ids[index + 1]} if index + 1 < depth else {"type": "commit", "sha": SHA}
            self.routes["/git/tags/" + sha] = {"sha": sha, "object": obj}
        return ids


@pytest.fixture
def api(monkeypatch):
    fixture = APIFixture()
    def build_opener(*handlers):
        assert any(isinstance(handler, gate.NoRedirect) for handler in handlers)
        assert any(isinstance(handler, urllib.request.ProxyHandler) and handler.proxies == {} for handler in handlers)
        return fixture
    monkeypatch.setattr(urllib.request, "build_opener", build_opener)
    return fixture


def verify(tmp_path, *, api, env_change=None, mode="resolve"):
    env = environment(tmp_path)
    env.update(env_change or {})
    return gate.verify_release(env, mode)


@pytest.mark.parametrize("mode", ["resolve", "recheck"])
@pytest.mark.parametrize("target,canonical", [("none", "none"), ("PYPI", "pypi"), ("testPYPI", "testpypi"), ("testPyPI", "testpypi")])
def test_release_gate_accepts_exact_commit_and_target(tmp_path, api, mode, target, canonical):
    assert verify(tmp_path, api=api, mode=mode, env_change={"REQUESTED_TARGET": target}) == {
        "sha": SHA, "tag": "v0.2.0", "target": canonical}
    assert api.calls == ["", "/git/ref/heads/master", "/git/ref/tags/v0.2.0",
                         "/git/ref/tags/v0.2.0", "", "/git/ref/heads/master"]
    assert all(response.read_sizes == [gate.MAX_METADATA_BYTES + 1] for response in api.responses)


@pytest.mark.parametrize("event", ["push", "pull_request", "pull_request_target", "workflow_run", "release", "", "workflow_dispatch\n"])
def test_only_manual_dispatch_can_authorize(tmp_path, api, event):
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api, env_change={"EVENT_NAME": event})
    assert not api.calls


@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/tags/v0.2.0", "refs/pull/1/merge", "master", "refs/heads/master\n", ""])
def test_no_arbitrary_pr_or_tag_workflow_context(tmp_path, api, ref):
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api, env_change={"WORKFLOW_REF": ref})
    assert not api.calls


@pytest.mark.parametrize("field", ["EXPECTED_SHA", "WORKFLOW_SHA"])
@pytest.mark.parametrize("sha", ["main", "a" * 39, "a" * 41, "A" * 40, "a" * 40 + "\n", "", "a" * 39 + "g", "a" * 40 + ";echo injected"])
def test_input_must_be_exact_40_not_symbolic_or_injected(tmp_path, api, field, sha):
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api, env_change={field: sha})
    assert not api.calls


@pytest.mark.parametrize("tag", ["", "0.2.0", "v01.2.0", "v1.02.0", "v1.2.03", "v1.2", "v1.2.3.4",
    "v1.2.3-01", "v1.2.3-", "v1.2.3+", "v1.2.3..", "v0.2.0\nsha=" + OTHER,
    "v0.2.0; echo injected", "v0.2.0/../../heads/master", "v0.2.0?x=y", " v0.2.0", "v1.2.3-" + "a" * 200])
def test_tag_semver_and_output_injection_fail_closed(tmp_path, api, tag):
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api, env_change={"REQUESTED_TAG": tag})
    assert not api.calls


@pytest.mark.parametrize("tag", ["v0.0.0", "v1.2.3-alpha.1", "v1.2.3-rc.0+build.007", "v1.2.3+linux-x86.64"])
def test_valid_semver_uses_locally_encoded_exact_ref(tmp_path, api, tag):
    api.routes["/git/ref/tags/" + urllib.parse.quote(tag, safe="")] = {
        "ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": SHA},
        "url": "https://evil.example/ignored"}
    assert verify(tmp_path, api=api, env_change={"REQUESTED_TAG": tag})["tag"] == tag
    assert not any("evil" in path for path in api.calls)


@pytest.mark.parametrize("target", ["pypi", "testpypi", "test PYPI", "other", "", "PYPI\nsha=" + OTHER])
def test_target_cannot_inject_or_bypass(tmp_path, api, target):
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api, env_change={"REQUESTED_TARGET": target})
    assert not api.calls


@pytest.mark.parametrize("repo", ["owner/project/extra", "owner/../project", "owner/project?x=y", "owner/project\n", "https://evil.example", ""])
def test_repository_cannot_change_api_origin(tmp_path, api, repo):
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api, env_change={"REPOSITORY": repo})
    assert not api.calls


@pytest.mark.parametrize("metadata", [{}, {"full_name": "fork/project", "default_branch": "master"},
    {"full_name": REPO}, {"full_name": REPO, "default_branch": "main"},
    {"full_name": REPO, "default_branch": "refs/heads/master"}])
def test_repository_requires_fixed_default_branch_and_provenance(tmp_path, api, metadata):
    api.routes[""] = metadata
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)


@pytest.mark.parametrize("change", [{"ref": "refs/heads/other"}, {"object": {"type": "commit", "sha": OTHER}},
    {"object": {"type": "tag", "sha": HEAD}}, {"object": {}}, {"object": None}])
def test_workflow_commit_is_current_default_branch_head(tmp_path, api, change):
    api.routes["/git/ref/heads/master"].update(change)
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)


def test_github_sha_fallback_is_exact_and_checked(tmp_path, api):
    env = environment(tmp_path)
    del env["WORKFLOW_SHA"]
    env["GITHUB_SHA"] = HEAD
    assert gate.verify_release(env)["sha"] == SHA


def test_missing_existing_tag_fails_not_noop_success(tmp_path, api):
    del api.routes["/git/ref/tags/v0.2.0"]
    with pytest.raises(gate.GateError, match="API request"):
        verify(tmp_path, api=api)


@pytest.mark.parametrize("obj", [{"type": "commit", "sha": OTHER}, {"type": "tree", "sha": SHA},
    {"type": "blob", "sha": SHA}, {"type": "commit", "sha": "main"}, {}, None])
def test_tag_must_match_expected_commit(tmp_path, api, obj):
    api.routes["/git/ref/tags/v0.2.0"]["object"] = obj
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)


@pytest.mark.parametrize("ref", ["refs/heads/v0.2.0", "refs/tags/v0.2.1", None])
def test_tag_exact_ref_provenance(tmp_path, api, ref):
    api.routes["/git/ref/tags/v0.2.0"]["ref"] = ref
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)


@pytest.mark.parametrize("depth", [1, 2, 10])
def test_annotated_release_tag_is_resolved_bounded(tmp_path, api, depth):
    api.annotate(depth)
    assert verify(tmp_path, api=api)["sha"] == SHA
    assert len([path for path in api.calls if path.startswith("/git/tags/")]) == depth * 2


def test_annotated_depth_eleven_fails_closed(tmp_path, api):
    api.annotate(11)
    with pytest.raises(gate.GateError, match="depth"):
        verify(tmp_path, api=api)
    assert len([path for path in api.calls if path.startswith("/git/tags/")]) == 10


def test_annotated_cycle_fails_closed(tmp_path, api):
    ids = api.annotate(2)
    api.routes["/git/tags/" + ids[-1]]["object"] = {"type": "tag", "sha": ids[0]}
    with pytest.raises(gate.GateError, match="cycle"):
        verify(tmp_path, api=api)


@pytest.mark.parametrize("change", [{"sha": OTHER}, {"sha": None}, {"object": None},
    {"object": {"type": "commit", "sha": OTHER}}, {"object": {"type": "tree", "sha": SHA}}])
def test_annotated_metadata_requires_exact_identity(tmp_path, api, change):
    ids = api.annotate(1)
    api.routes["/git/tags/" + ids[0]].update(change)
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)


@pytest.mark.parametrize("mode", ["resolve", "recheck"])
def test_tag_movement_during_resolution_fails_closed(tmp_path, api, mode):
    ref = copy.deepcopy(api.routes["/git/ref/tags/v0.2.0"])
    moved = dict(ref, object={"type": "commit", "sha": OTHER})
    api.sequences["/git/ref/tags/v0.2.0"] = [ref, moved]
    with pytest.raises(gate.GateError, match="moved"):
        verify(tmp_path, api=api, mode=mode)


def test_annotation_replacement_same_commit_is_also_movement(tmp_path, api):
    original = copy.deepcopy(api.routes["/git/ref/tags/v0.2.0"])
    api.annotate(1)
    api.sequences["/git/ref/tags/v0.2.0"] = [original]
    with pytest.raises(gate.GateError, match="moved"):
        verify(tmp_path, api=api)


def test_annotation_object_change_during_resolution_fails_closed(tmp_path, api):
    ids = api.annotate(1)
    original = copy.deepcopy(api.routes["/git/tags/" + ids[0]])
    api.sequences["/git/tags/" + ids[0]] = [original, dict(original, object={"type": "commit", "sha": OTHER})]
    with pytest.raises(gate.GateError, match="moved"):
        verify(tmp_path, api=api)


@pytest.mark.parametrize("path,moved", [("", {"full_name": REPO, "default_branch": "main"}),
    ("/git/ref/heads/master", {"ref": "refs/heads/master", "object": {"type": "commit", "sha": OTHER}})])
def test_default_context_cannot_drift_during_gate(tmp_path, api, path, moved):
    api.sequences[path] = [copy.deepcopy(api.routes[path]), moved]
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)


def test_recheck_rejects_previously_verified_tag_moved_to_new_commit(tmp_path, api):
    assert verify(tmp_path, api=api)["sha"] == SHA
    api.routes["/git/ref/tags/v0.2.0"]["object"]["sha"] = OTHER
    with pytest.raises(gate.GateError, match="expected SHA"):
        verify(tmp_path, api=api, mode="recheck")


@pytest.mark.parametrize("change", [
    {"url": "https://evil.example/metadata"}, {"status": 302},
    {"headers": {"Content-Length": str(gate.MAX_METADATA_BYTES + 1)}},
    {"headers": {"Content-Length": "invalid"}}, {"raw": b"{"},
    {"raw": b"\xff"}, {"raw": b"[]"}, {"raw": b'{"full_name":"one","full_name":"two"}'},
    {"raw": b" " * (gate.MAX_METADATA_BYTES + 1)},
    {"raw": b'{"nested":' + b'[' * 2000 + b'0' + b']' * 2000 + b'}'},
    {"headers": {"Link": '<https://evil.example>; rel="next"'}, "raw": b"[]"},
])
def test_untrusted_redirect_malformed_or_oversized_api_metadata(tmp_path, api, change):
    api.response_changes[""] = change
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)
    assert api.calls == [""]


def test_redirect_handler_refuses_before_sending_credentials():
    with pytest.raises(gate.GateError, match="redirect"):
        gate.NoRedirect().redirect_request(None, None, 302, "moved", {}, "https://evil.example")


@pytest.mark.parametrize("error", [urllib.error.URLError(TOKEN), OSError(TOKEN),
    urllib.error.HTTPError(BASE, 403, TOKEN, {}, None), TimeoutError(TOKEN)])
def test_api_error_never_leaks_token(tmp_path, api, monkeypatch, capsys, error):
    api.sequences[""] = [error]
    for key, value in environment(tmp_path).items():
        monkeypatch.setenv(key, value)
    assert gate.main(["--mode", "resolve"]) == 1
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("token", ["", "value\rheader", "value\nheader"])
def test_missing_or_header_injected_token_rejected(tmp_path, api, token):
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api, env_change={"GH_TOKEN": token})
    assert not api.calls


def test_api_origin_override_is_forbidden(tmp_path, api):
    with pytest.raises(gate.GateError, match="origin"):
        verify(tmp_path, api=api, env_change={"GITHUB_API_URL": "https://evil.example"})
    assert not api.calls


@pytest.mark.parametrize("mode", ["resolve", "recheck"])
def test_cli_writes_only_env_safe_verified_outputs(tmp_path, api, monkeypatch, capsys, mode):
    for key, value in environment(tmp_path).items():
        monkeypatch.setenv(key, value)
    assert gate.main(["--mode", mode]) == 0
    assert (tmp_path / "output").read_text() == f"sha={SHA}\ntag=v0.2.0\ntarget=pypi\n"
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err


def test_cli_denial_never_emits_partial_authorization(tmp_path, api, monkeypatch):
    for key, value in environment(tmp_path).items():
        monkeypatch.setenv(key, value)
    api.routes["/git/ref/tags/v0.2.0"]["object"]["sha"] = OTHER
    assert gate.main(["--mode", "resolve"]) == 1
    assert not (tmp_path / "output").exists()


def test_missing_env_is_denied_not_an_unhandled_traceback(tmp_path, api, monkeypatch, capsys):
    for key in environment(tmp_path):
        monkeypatch.delenv(key, raising=False)
    assert gate.main(["--mode", "resolve"]) == 1
    assert "Traceback" not in capsys.readouterr().err


def test_no_previous_run_id_is_required_or_consulted(tmp_path, api):
    assert verify(tmp_path, api=api, env_change={"RUN_ID": "garbage;not a gate", "TESTED_RUN_ID": "123"})["sha"] == SHA
    assert not any("actions" in path for path in api.calls)
