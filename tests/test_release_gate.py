"""Exercise the real release gate with credential-free API and local-Git fixtures.

No real Git, network, target source execution or JVM is used. The production
Git graph parser and BFS run against canned read-only command results.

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
        self.last_metadata = {}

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
        self.last_metadata[path] = copy.deepcopy(value)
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
    fixture.git_calls = []
    fixture.graph_text = f"{HEAD} {SHA}\n{SHA}"
    fixture.git_changes = {}
    def fake_git(self, args):
        fixture.git_calls.append(args)
        if args in fixture.git_changes:
            value = fixture.git_changes[args]
            if isinstance(value, Exception):
                raise value
            return value
        if args == ("rev-parse", "--is-shallow-repository"):
            return "false"
        if args == ("rev-parse", "--verify", "--end-of-options", "HEAD"):
            return HEAD
        if args[0] == "cat-file":
            return ""
        if args[0] == "rev-list":
            return fixture.graph_text
        if args[0] == "rev-parse" and args[-1].startswith("refs/tags/"):
            ref = args[-1]
            tag = ref[len("refs/tags/"):].removesuffix("^{commit}")
            if ref.endswith("^{commit}"):
                return SHA
            path = "/git/ref/tags/" + urllib.parse.quote(tag, safe="")
            return fixture.last_metadata.get(path, fixture.routes[path])["object"]["sha"]
        raise AssertionError("unexpected Git command: " + repr(args))
    monkeypatch.setattr(gate.LocalGitGraph, "_run", fake_git)
    return fixture


def verify(tmp_path, *, api, env_change=None, mode="resolve"):
    env = environment(tmp_path)
    env.update(env_change or {})
    return gate.verify_release(env, mode)


@pytest.mark.parametrize("mode", ["resolve", "recheck"])
@pytest.mark.parametrize("target,canonical", [("none", "none"), ("PYPI", "pypi"), ("testPYPI", "testpypi"), ("testPyPI", "testpypi")])
def test_release_gate_accepts_exact_commit_and_target(tmp_path, api, mode, target, canonical):
    expected = {"sha": SHA, "tag": "v0.2.0", "target": canonical}
    if mode == "resolve":
        expected.update({"branch": "master", "head": HEAD})
    assert verify(tmp_path, api=api, mode=mode, env_change={"REQUESTED_TARGET": target}) == expected
    assert api.calls.count("/git/ref/tags/v0.2.0") == 2
    assert api.calls.count("/git/ref/heads/master") == (4 if mode == "resolve" else 2)
    assert bool(api.git_calls) == (mode == "resolve")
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


@pytest.mark.parametrize("tag", ["0.2.0", "v01.2.0", "v1.02.0", "v1.2.03", "v1.2", "v1.2.3.4",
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
    expected = f"sha={SHA}\ntag=v0.2.0\ntarget=pypi\n"
    if mode == "resolve":
        expected += f"branch=master\nhead={HEAD}\n"
    assert (tmp_path / "output").read_text() == expected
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


def tag_route(api, tag, sha):
    api.routes["/git/ref/tags/" + urllib.parse.quote(tag, safe="")] = {
        "ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": sha}}
    api.git_changes[("rev-parse", "--verify", "--end-of-options", "refs/tags/" + tag)] = sha
    api.git_changes[("rev-parse", "--verify", "--end-of-options", "refs/tags/" + tag + "^{commit}")] = sha


def listing(api, names, page=1):
    path = f"/tags?per_page=100&page={page}"
    api.routes[path] = [{"name": name, "commit": {"sha": OTHER},
                         "url": "https://evil.example/not-followed"} for name in names]
    return path


def discover(tmp_path, api, **changes):
    env = environment(tmp_path)
    env.pop("EXPECTED_SHA")
    env.pop("REQUESTED_TAG")
    env.update(changes)
    return gate.verify_release(env)


def test_manual_default_discovers_nearest_without_expected_sha(tmp_path, api):
    listing(api, ["v0.2.0", "not-a-version", "v999.0.0"])
    tag_route(api, "v999.0.0", OTHER)
    api.graph_text = f"{HEAD} {SHA}\n{SHA} {OTHER}\n{OTHER}"
    assert discover(tmp_path, api) == {"sha": SHA, "tag": "v0.2.0", "target": "pypi",
                                      "branch": "master", "head": HEAD}
    assert api.calls.count("/tags?per_page=100&page=1") == 2
    assert not any("not-a-version" in call or "evil" in call for call in api.calls)


@pytest.mark.parametrize("branch", ["release/next", "版本/稳定"])
@pytest.mark.parametrize("annotated", [False, True])
def test_target_branch_is_independent_encoded_and_snapshot_frozen(tmp_path, api, branch, annotated):
    path = "/git/ref/heads/" + urllib.parse.quote(branch, safe="")
    api.routes[path] = {"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": OTHER}}
    api.graph_text = f"{OTHER} {SHA}\n{SHA}"
    listing(api, ["v0.2.0"])
    if annotated:
        api.annotate(2)
    result = discover(tmp_path, api, TARGET_BRANCH=branch)
    assert result["branch"] == branch and result["head"] == OTHER and result["sha"] == SHA
    assert api.calls.count(path) == 2
    assert ("rev-parse", "--verify", "--end-of-options", "HEAD") in api.git_calls
    assert ("cat-file", "-e", OTHER + "^{commit}") in api.git_calls
    assert not any("checkout" in call or "fetch" in call for call in api.git_calls)


@pytest.mark.parametrize("branch", ["../master", "-x", "x/-y", "/x", "x/", "x//y", "x.lock", "x.lock/y",
    "x/.y", "x..y", "x@{y", "x~y", "x^y", "x?y", "x*y", "x[y", "x]y", "x:y", "x\\y",
    "x\ny", "x\ry", "x y", "x\ty", "x\x00y", "@", "x.", "x" * 201, "\ud800"])
def test_target_branch_ref_injection_rejected_before_any_io(tmp_path, api, branch):
    with pytest.raises(gate.GateError, match="branch"):
        verify(tmp_path, api=api, env_change={"TARGET_BRANCH": branch})
    assert not api.calls and not api.git_calls


@pytest.mark.parametrize("branch", [None, ""])
def test_target_branch_default_is_master(tmp_path, api, branch):
    env = environment(tmp_path)
    if branch is not None:
        env["TARGET_BRANCH"] = branch
    assert gate.verify_release(env)["branch"] == "master"


@pytest.mark.parametrize("graph_text", [
    f"{HEAD} {SHA} {OTHER}\n{SHA}\n{OTHER}",
    f"{HEAD} {OTHER} {SHA}\n{OTHER}\n{SHA}",
])
def test_equal_distance_tags_on_merge_parents_are_ambiguous(tmp_path, api, graph_text):
    api.graph_text = graph_text
    tag_route(api, "v9.0.0", OTHER)
    listing(api, ["v0.2.0", "v9.0.0"])
    with pytest.raises(gate.GateError, match="ambiguous"):
        discover(tmp_path, api)


def test_multiple_tags_on_same_commit_are_ambiguous(tmp_path, api):
    tag_route(api, "v0.2.1", SHA)
    listing(api, ["v0.2.1", "v0.2.0"])
    with pytest.raises(gate.GateError, match="ambiguous"):
        discover(tmp_path, api)


def test_merge_side_branch_tag_can_be_nearer_than_first_parent(tmp_path, api):
    intermediate = "d" * 40
    api.graph_text = f"{HEAD} {intermediate} {OTHER}\n{intermediate} {SHA}\n{SHA}\n{OTHER}"
    tag_route(api, "v0.1.0", OTHER)
    listing(api, ["v0.2.0", "v0.1.0"])
    assert discover(tmp_path, api)["tag"] == "v0.1.0"


def test_parent_distance_uses_shortest_path_not_first_visit_dfs(tmp_path, api):
    middle = "d" * 40
    api.graph_text = f"{HEAD} {middle} {SHA}\n{middle} {OTHER}\n{OTHER} {SHA}\n{SHA}"
    assert gate.LocalGitGraph().distances(HEAD, HEAD)[SHA] == 1


def test_explicit_historical_override_need_not_be_nearest(tmp_path, api):
    api.graph_text = f"{HEAD} {OTHER}\n{OTHER} {SHA}\n{SHA}"
    tag_route(api, "v0.3.0", OTHER)
    assert verify(tmp_path, api=api)["tag"] == "v0.2.0"
    assert not any(call.startswith("/tags?") for call in api.calls)


def test_explicit_override_must_be_target_ancestor(tmp_path, api):
    api.graph_text = HEAD
    with pytest.raises(gate.GateError, match="ancestor"):
        verify(tmp_path, api=api)


@pytest.mark.parametrize("names", [[], ["latest", "v01.2.0", "v1.2.3-01", "\ud800"], ["v9.0.0"]])
def test_discovery_with_no_valid_ancestor_tag_fails_closed(tmp_path, api, names):
    listing(api, names)
    tag_route(api, "v9.0.0", OTHER)
    with pytest.raises(gate.GateError, match="ancestor"):
        discover(tmp_path, api)


def test_nonancestor_tag_need_not_exist_in_local_checkout(tmp_path, api):
    tag_route(api, "v9.0.0", OTHER)
    listing(api, ["v9.0.0", "v0.2.0"])
    api.git_changes[("rev-parse", "--verify", "--end-of-options", "refs/tags/v9.0.0")] = gate.GateError("absent")
    assert discover(tmp_path, api)["sha"] == SHA
    assert not any("v9.0.0" in " ".join(args) for args in api.git_calls)


@pytest.mark.parametrize("which,value", [
    ("raw", OTHER), ("peeled", OTHER), ("raw", "refs/heads/master"),
    ("raw", gate.GateError("missing local tag")),
])
def test_api_local_tag_binding_mismatch_denied(tmp_path, api, which, value):
    ref = "refs/tags/v0.2.0" + ("^{commit}" if which == "peeled" else "")
    api.git_changes[("rev-parse", "--verify", "--end-of-options", ref)] = value
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)


@pytest.mark.parametrize("args,value", [
    (("rev-parse", "--is-shallow-repository"), "true"),
    (("rev-parse", "--verify", "--end-of-options", "HEAD"), OTHER),
    (("cat-file", "-e", HEAD + "^{commit}"), gate.GateError("missing snapshot")),
])
def test_incomplete_or_wrong_trusted_checkout_fails_without_fetch(tmp_path, api, args, value):
    api.git_changes[args] = value
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)
    assert not any(call[0] == "fetch" for call in api.git_calls)


@pytest.mark.parametrize("graph_text", ["", f"{HEAD} {SHA}", f"{HEAD}\n{HEAD}",
    f"{HEAD}\n{SHA}", f"{HEAD} symbolic\n{SHA}"])
def test_malformed_incomplete_local_graph_denied(tmp_path, api, graph_text):
    api.graph_text = graph_text
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api)


def test_commit_walk_limit_is_fail_closed(tmp_path, api, monkeypatch):
    monkeypatch.setattr(gate, "MAX_COMMITS", 2)
    api.graph_text = f"{HEAD} {OTHER}\n{OTHER} {SHA}\n{SHA}"
    with pytest.raises(gate.GateError, match="commit walk"):
        verify(tmp_path, api=api)
    assert ("rev-list", "--parents", "--max-count=3", HEAD, "--") in api.git_calls


def test_bounded_tag_pagination_ignores_link_headers(tmp_path, api):
    path = listing(api, ["invalid-" + str(i) for i in range(100)])
    api.response_changes[path] = {"headers": {"Link": '<https://evil.example>; rel="next"'}}
    listing(api, ["v0.2.0"], page=2)
    assert discover(tmp_path, api)["sha"] == SHA
    assert api.calls.count("/tags?per_page=100&page=2") == 2
    assert not any("evil" in call for call in api.calls)


def test_tag_limit_includes_invalid_tags_and_fails_not_truncates(tmp_path, api, monkeypatch):
    monkeypatch.setattr(gate, "MAX_TAGS", 100)
    listing(api, ["invalid-" + str(i) for i in range(100)])
    listing(api, ["v0.2.0"], page=2)
    with pytest.raises(gate.GateError, match="enumeration exceeds"):
        discover(tmp_path, api)


@pytest.mark.parametrize("value", [{}, [None], [{"name": None}], [{"name": "v0.2.0"}] * 2])
def test_tag_pagination_metadata_malformed_or_duplicate_denied(tmp_path, api, value):
    api.routes["/tags?per_page=100&page=1"] = value
    with pytest.raises(gate.GateError):
        discover(tmp_path, api)


@pytest.mark.parametrize("path", ["/tags?per_page=100&page=1", "/git/ref/heads/master?x=1",
    "//evil.example", "/tags#fragment"])
def test_api_arbitrary_queries_and_fragments_rejected(api, path):
    client = gate.GitHubAPI(REPO, TOKEN)
    if path == "//evil.example":
        # It remains a same-origin repository path; cannot select another host.
        with pytest.raises(gate.GateError):
            client.get(path)
        assert all(call.startswith("/") for call in api.calls)
    else:
        with pytest.raises(gate.GateError, match="path"):
            client.get(path)
        assert not api.calls


@pytest.mark.parametrize("page", [0, 22, -1, True, "1", "1&evil=1"])
def test_api_only_fixed_bounded_tag_page_queries(api, page):
    with pytest.raises(gate.GateError, match="page"):
        gate.GitHubAPI(REPO, TOKEN).get("/tags", tag_page=page)
    assert not api.calls


def test_branch_head_drift_cannot_change_frozen_selection(tmp_path, api):
    branch = "release/next"
    path = "/git/ref/heads/release%2Fnext"
    api.routes[path] = {"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": HEAD}}
    api.sequences[path] = [copy.deepcopy(api.routes[path]),
                           {"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": OTHER}}]
    with pytest.raises(gate.GateError, match="HEAD moved"):
        verify(tmp_path, api=api, env_change={"TARGET_BRANCH": branch})


def test_tag_listing_drift_is_denied_not_rediscovered(tmp_path, api):
    path = listing(api, ["v0.2.0"])
    api.sequences[path] = [copy.deepcopy(api.routes[path]), []]
    with pytest.raises(gate.GateError, match="listing moved"):
        discover(tmp_path, api)


def test_nonselected_candidate_drift_is_also_denied(tmp_path, api):
    tag_route(api, "v9.0.0", OTHER)
    listing(api, ["v0.2.0", "v9.0.0"])
    path = "/git/ref/tags/v9.0.0"
    old = copy.deepcopy(api.routes[path])
    api.sequences[path] = [old, dict(old, object={"type": "commit", "sha": SHA})]
    with pytest.raises(gate.GateError, match="moved"):
        discover(tmp_path, api)


@pytest.mark.parametrize("field", ["EXPECTED_SHA", "REQUESTED_TAG"])
@pytest.mark.parametrize("value", [None, ""])
def test_recheck_requires_internal_frozen_sha_and_tag(tmp_path, api, field, value):
    env = environment(tmp_path)
    if value is None:
        env.pop(field)
    else:
        env[field] = value
    with pytest.raises(gate.GateError):
        gate.verify_release(env, "recheck")
    assert not api.calls and not api.git_calls


def test_recheck_does_not_rediscover_or_consult_target_graph(tmp_path, api):
    assert verify(tmp_path, api=api, mode="recheck", env_change={"TARGET_BRANCH": "invalid\nbranch"})["sha"] == SHA
    assert not api.git_calls
    assert not any(call.startswith("/tags?") for call in api.calls)


def fast_forward(api):
    api.routes["/git/ref/heads/master"]["object"]["sha"] = OTHER
    api.routes["/compare/" + HEAD + "..." + OTHER] = {
        "status": "ahead", "ahead_by": 1, "behind_by": 0,
        "base_commit": {"sha": HEAD}, "merge_base_commit": {"sha": HEAD}}
    return "/compare/" + HEAD + "..." + OTHER


def test_recheck_trusted_master_may_fast_forward(tmp_path, api):
    path = fast_forward(api)
    assert verify(tmp_path, api=api, mode="recheck")["sha"] == SHA
    assert api.calls.count(path) == 2 and not api.git_calls


def test_resolve_trusted_master_fast_forward_with_separate_fixed_target(tmp_path, api):
    fast_forward(api)
    api.routes["/git/ref/heads/release"] = {"ref": "refs/heads/release", "object": {"type": "commit", "sha": HEAD}}
    assert verify(tmp_path, api=api, env_change={"TARGET_BRANCH": "release"})["head"] == HEAD


@pytest.mark.parametrize("change", [{"status": "diverged"}, {"status": "behind"}, {"status": "identical"},
    {"ahead_by": 0}, {"ahead_by": True}, {"behind_by": 1}, {"behind_by": False},
    {"base_commit": {"sha": SHA}}, {"merge_base_commit": {"sha": SHA}}, {"base_commit": None}])
def test_trusted_master_unrelated_or_invalid_compare_denied(tmp_path, api, change):
    path = fast_forward(api)
    api.routes[path].update(change)
    with pytest.raises(gate.GateError):
        verify(tmp_path, api=api, mode="recheck")


def test_git_subprocess_is_fixed_readonly_sanitized_and_bounded(monkeypatch):
    calls = []
    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        class Result:
            returncode = 0
            stdout = b"false\n"
        return Result()
    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setenv("GIT_DIR", "attacker")
    # Load a fresh module so the fixture's _run patch cannot hide subprocess tests.
    spec = importlib.util.spec_from_file_location("release_gate_unpatched", ROOT / "scripts/release-gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.LocalGitGraph()._run(("rev-parse", "--is-shallow-repository")) == "false"
    argv, kwargs = calls[0]
    assert argv[0] == "git" and argv[-2:] == ["rev-parse", "--is-shallow-repository"]
    assert kwargs["shell"] is False and kwargs["timeout"] == 30 and kwargs["check"] is False
    assert kwargs["stdin"] == gate.subprocess.DEVNULL
    assert TOKEN not in repr(kwargs) and "GIT_DIR" not in kwargs["env"]
    assert kwargs["env"]["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1"


@pytest.mark.parametrize("failure", ["exit", "bytes", "utf8", "timeout", "os"])
def test_git_failure_is_safe_and_fail_closed(monkeypatch, failure):
    def fake_run(*args, **kwargs):
        if failure == "timeout":
            raise gate.subprocess.TimeoutExpired(TOKEN, 30)
        if failure == "os":
            raise OSError(TOKEN)
        class Result:
            returncode = 1 if failure == "exit" else 0
            stdout = b"\xff" if failure == "utf8" else b"x" * (gate.MAX_GIT_BYTES + 1) if failure == "bytes" else b""
        return Result()
    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    with pytest.raises(gate.GateError) as error:
        gate.LocalGitGraph()._run(("rev-parse", "--is-shallow-repository"))
    assert TOKEN not in str(error.value)
