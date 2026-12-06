"""Offline contracts for the *actual* manual release workflow.

These tests do not dispatch Actions, contact GitHub/PyPI, invoke Git/JVMs, or
execute project build scripts. Trusted gate commands are extracted from YAML;
their actual data-only tools run against temporary package bytes and a
factory-patched urllib transport. This
is not evidence of hosted runner/public integration/trusted-publisher success.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import io
import importlib.util
import json
import shlex
import os
import tarfile
import zipfile
from pathlib import Path
import re
import urllib.error
import urllib.request
import urllib.parse
import subprocess
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
OTHER = "b" * 40
HEAD = "c" * 40
REPO = "owner/project"
TOKEN = "offline-fixture-token"
TAG = "v0.2.0"
CAP = 1024 * 1024


def workflow(name="publish.yml"):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def triggers(document):
    # PyYAML's YAML 1.1 loader treats the unquoted Actions `on` key as True.
    value = document.get("on", document.get(True))
    assert isinstance(value, dict), "workflow trigger map missing"
    return value


def needs(job):
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else value


def roles(document):
    jobs = document["jobs"]
    publish = [key for key, job in jobs.items() if job.get("permissions", {}).get("id-token") == "write"]
    release = [key for key, job in jobs.items() if job.get("permissions", {}).get("contents") == "write"]
    validate = [key for key, job in jobs.items() if job.get("uses") == "./.github/workflows/test.yml"]
    public = [key for key, job in jobs.items() if job.get("uses") == "./.github/workflows/integration.yml"]
    build = [key for key, job in jobs.items() if any("upload-artifact@" in s.get("uses", "") for s in job.get("steps", []))]
    assert all(len(items) == 1 for items in (publish, release, validate, public, build))
    roots = [key for key, job in jobs.items() if not needs(job)]
    assert len(roots) == 1, "exactly one trusted resolution job must precede all workloads"
    return dict(zip(("publish", "release", "validate", "public", "build", "verify"),
                    [publish[0], release[0], validate[0], public[0], build[0], roots[0]]))


def context(*, event="workflow_dispatch", ref="refs/heads/master", target="pypi", outcomes=None):
    return {"github.event_name": event, "github.ref": ref,
            "target": target, "outcomes": outcomes or {}}


def expression(value, ctx, dependencies=(), *, cancelled=False):
    """Small fail-closed evaluator, not a pretend workflow with fixed job names.

    Only the reviewed boolean subset is accepted. Unknown syntax/functions fail
    the test rather than silently claiming that an unfamiliar guard is safe.
    GitHub adds success() unless an explicit status function is present.
    """
    body = value.strip()
    if body.startswith("${{"):
        assert body.endswith("}}")
        body = body[3:-2].strip()
    atoms = {}
    status = ctx["outcomes"]
    def atom(match):
        token = match[0]
        key = "a" + str(len(atoms))
        if token in ("always()", "success()", "failure()", "cancelled()"):
            result = {"always()": True, "success()": all(status.get(n) == "success" for n in dependencies),
                      "failure()": any(status.get(n) == "failure" for n in dependencies),
                      "cancelled()": cancelled or any(status.get(n) == "cancelled" for n in dependencies)}[token]
        elif token.endswith(".outputs.target"):
            result = ctx["target"]
        elif token.endswith(".result"):
            result = status.get(token.split(".")[1], "skipped")
        else:
            assert token in ctx, "unknown expression atom: " + token
            result = ctx[token]
        atoms[key] = result
        return key
    explicit_status = bool(re.search(r"\b(?:always|success|failure|cancelled)\(\)", body))
    body = re.sub(r"\b(?:always|success|failure|cancelled)\(\)|github\.[a-z_]+|needs\.[a-zA-Z0-9_-]+\.(?:outputs\.target|result)", atom, body)
    body = body.replace("&&", " and ").replace("||", " or ")
    body = re.sub(r"!(?!=)", " not ", body).strip()
    node = ast.parse(body, mode="eval")
    def evaluate(n):
        if isinstance(n, ast.Expression):
            return evaluate(n.body)
        if isinstance(n, ast.Constant):
            assert isinstance(n.value, (bool, str))
            return n.value
        if isinstance(n, ast.Name):
            assert n.id in atoms
            return atoms[n.id]
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            return not evaluate(n.operand)
        if isinstance(n, ast.BoolOp):
            values = [evaluate(item) for item in n.values]
            assert isinstance(n.op, (ast.And, ast.Or))
            return all(values) if isinstance(n.op, ast.And) else any(values)
        if isinstance(n, ast.Compare):
            left = evaluate(n.left)
            for op, right in zip(n.ops, n.comparators):
                right = evaluate(right)
                assert isinstance(op, (ast.Eq, ast.NotEq))
                if (left == right) != isinstance(op, ast.Eq):
                    return False
                left = right
            return True
        raise AssertionError("unsupported workflow expression: " + ast.dump(n))
    result = bool(evaluate(node))
    if not explicit_status:
        result = result and all(status.get(n) == "success" for n in dependencies) and not cancelled
    return result


def runnable(job, ctx):
    return expression(job.get("if", "success()"), ctx, needs(job))


def graph_outcomes(document, ctx):
    """Propagate fixture outcomes through the actual YAML DAG, including skips.

    This models only job guards/dependencies, not hosted execution or matrix work.
    A supplied outcome cannot make a job run before its real prerequisites pass.
    """
    jobs = document["jobs"]
    requested = ctx["outcomes"]
    assert set(requested) <= set(jobs), "fixture outcome must belong to an actual job"
    assert all(set(needs(job)) <= set(jobs) for job in jobs.values()), "unknown DAG prerequisite"
    pending = dict(jobs)
    outcomes = {}
    while pending:
        ready = [key for key, job in pending.items() if all(dep in outcomes for dep in needs(job))]
        assert ready, "actual workflow DAG contains a cycle"
        for key in ready:
            job = pending.pop(key)
            current = dict(ctx, outcomes=outcomes)
            outcomes[key] = requested.get(key, "success") if runnable(job, current) else "skipped"
    return outcomes


def steps(document, role):
    return document["jobs"][roles(document)[role]]["steps"]


def inline_steps(document, role):
    found = [s for s in steps(document, role) if "release-gate.py --mode recheck" in s.get("run", "") and not 'gh api --method PATCH "repos/$REPOSITORY/releases/$VERIFIED_RELEASE_ID" -F draft=false --silent' in s.get("run", "")]
    assert found, "actual trusted tag gate command must exist"
    return found


def test_yaml_on_normalization_is_not_a_false_green():
    assert triggers(yaml.safe_load("on:\n  workflow_dispatch:\n")) == {"workflow_dispatch": None}
    assert triggers(yaml.safe_load("'on':\n  workflow_dispatch:\n")) == {"workflow_dispatch": None}


def test_ci_push_and_pr_have_no_filters_and_publish_is_manual_only():
    ci = triggers(workflow("test.yml"))
    assert "push" in ci and ci["push"] in (None, {})
    assert "pull_request" in ci and ci["pull_request"] in (None, {})
    release = workflow()
    dispatch = triggers(release)
    assert set(dispatch) == {"workflow_dispatch"}
    inputs = dispatch["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"target_branch", "release_tag", "publish_target"}
    assert inputs["target_branch"]["required"] is False
    assert inputs["target_branch"]["type"] == "string" and inputs["target_branch"]["default"] == "master"
    assert inputs["release_tag"]["required"] is False
    assert inputs["release_tag"]["type"] == "string" and inputs["release_tag"]["default"] == ""
    assert inputs["publish_target"]["default"] == "none"
    assert inputs["publish_target"]["type"] == "choice"
    assert inputs["publish_target"]["options"] == ["none", "PYPI", "testPYPI"]
    assert release["permissions"] == {"contents": "read"}
    assert release["concurrency"] == {"group": "manual-release", "cancel-in-progress": False}


@pytest.mark.parametrize("event", ["workflow_dispatch", "push", "pull_request", "pull_request_target", "workflow_run", "release", "", "workflow_dispatch\n"])
@pytest.mark.parametrize("ref", ["refs/heads/master", "refs/heads/main", "refs/tags/v0.2.0", "refs/pull/1/merge", "master", "refs/heads/master\n"])
def test_trusted_master_job_guard_precedes_checkout_for_all_contexts(event, ref):
    doc = workflow()
    job = doc["jobs"][roles(doc)["verify"]]
    assert "if" in job and not needs(job)
    assert runnable(job, context(event=event, ref=ref)) is (event == "workflow_dispatch" and ref == "refs/heads/master")
    checkout = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"ref": "${{ github.sha }}", "fetch-depth": 0, "fetch-tags": True, "persist-credentials": False}
    assert not job.get("continue-on-error", False)


def resolve_step(document):
    job = document["jobs"][roles(document)["verify"]]
    found = [s for s in job["steps"] if "release-gate.py --mode resolve" in s.get("run", "")]
    assert len(found) == 1, "one actual trusted resolve command is required"
    return found[0]


def test_actual_resolution_env_freezes_identity_without_dispatch_expected_sha():
    doc = workflow()
    job = doc["jobs"][roles(doc)["verify"]]
    step = resolve_step(doc)
    assert step["run"] == "python scripts/release-gate.py --mode resolve"
    assert step["env"]["TARGET_BRANCH"] == "${{ inputs.target_branch || 'master' }}"
    assert step["env"]["REQUESTED_TAG"] == "${{ inputs.release_tag }}"
    assert step["env"]["REQUESTED_TARGET"] == "${{ inputs.publish_target }}"
    assert step["env"]["WORKFLOW_SHA"] == "${{ github.sha }}"
    assert "EXPECTED_SHA" not in step["env"]
    assert set(job["outputs"]) == {"sha", "tag", "target", "branch", "head"}
    for key in job["outputs"]:
        assert job["outputs"][key] == "${{ steps." + step["id"] + ".outputs." + key + " }}"


@pytest.mark.parametrize("role", ["build", "publish", "release"])
def test_actual_recheck_env_uses_frozen_outputs_not_inputs_or_rediscovery(role):
    doc = workflow()
    verify = roles(doc)["verify"]
    for step in inline_steps(doc, role):
        assert step["env"]["EXPECTED_SHA"] == "${{ needs." + verify + ".outputs.sha }}"
        assert step["env"]["REQUESTED_TAG"] == "${{ needs." + verify + ".outputs.tag }}"
        assert "TARGET_BRANCH" not in step["env"]
        assert "inputs.release_tag" not in json.dumps(step)
        assert "inputs.expected_sha" not in json.dumps(doc)
        assert "--mode resolve" not in step["run"]


def test_verified_sha_flows_through_full_same_run_prerequisites():
    doc = workflow()
    ids = roles(doc)
    jobs = doc["jobs"]
    verified = "${{ needs." + ids["verify"] + ".outputs.sha }}"
    assert needs(jobs[ids["validate"]]) == [ids["verify"]]
    assert set(needs(jobs[ids["public"]])) >= {ids["verify"], ids["validate"]}
    assert jobs[ids["validate"]]["with"]["ref"] == verified
    assert jobs[ids["public"]]["with"]["ref"] == verified
    assert jobs[ids["public"]]["with"]["scope"] == "full"
    assert jobs[ids["public"]]["with"]["require_complete"] is True
    assert set(needs(jobs[ids["public"]])) == {ids[k] for k in ("verify", "validate", "build")}
    for key in jobs[ids["build"]]["outputs"]:
        if key.startswith("bridge_"):
            assert jobs[ids["public"]]["with"][key] == "${{ needs." + ids["build"] + ".outputs." + key + " }}"
    assert needs(jobs[ids["build"]]) == [ids["verify"]]
    assert set(needs(jobs[ids["publish"]])) >= {ids[k] for k in ("verify", "validate", "public", "build")}
    assert set(needs(jobs[ids["release"]])) >= {ids[k] for k in ("verify", "validate", "public", "build")}
    assert ids["release"] in needs(jobs[ids["publish"]])
    checkouts = [s for s in jobs[ids["build"]]["steps"] if s.get("uses", "").startswith("actions/checkout@")]
    assert len(checkouts) == 2
    assert checkouts[0]["with"] == {"ref": "${{ github.sha }}", "path": "trusted-tools", "persist-credentials": False}
    assert checkouts[1]["with"] == {"ref": verified, "persist-credentials": False, "path": "source"}
    assert jobs[ids["build"]]["steps"].index(inline_steps(doc, "build")[0]) < jobs[ids["build"]]["steps"].index(checkouts[1])
    for role in ("verify", "validate", "public", "build"):
        assert jobs[ids[role]].get("permissions", doc["permissions"]) == {"contents": "read"}


@pytest.mark.parametrize("role", ["validate", "public", "build", "publish", "release"])
@pytest.mark.parametrize("bad", ["failure", "cancelled", "skipped", "", "timed_out", "neutral"])
def test_each_actual_prerequisite_non_success_blocks_downstream(role, bad):
    doc = workflow()
    job = doc["jobs"][roles(doc)[role]]
    prerequisites = needs(job)
    assert prerequisites, "missing prerequisite is not green"
    outcomes = {key: "success" for key in doc["jobs"]}
    assert runnable(job, context(outcomes=outcomes)), "positive counterexample: all-success must run"
    for key in prerequisites:
        changed = dict(outcomes, **{key: bad})
        assert not runnable(job, context(outcomes=changed)), f"{role} accepted {key}={bad}"
    assert not job.get("continue-on-error", False)
    assert all(not s.get("continue-on-error", False) for s in job.get("steps", []))


@pytest.mark.parametrize("target", ["none", "pypi", "testpypi"])
def test_verified_tag_starts_readonly_build_and_ci_in_parallel(target):
    doc = workflow()
    ids = roles(doc)
    jobs = doc["jobs"]
    ctx = context(target=target, outcomes={ids["verify"]: "success"})
    ready = {key for key, job in jobs.items() if needs(job) and runnable(job, ctx)}
    assert ready == {ids["build"], ids["validate"]}
    assert needs(jobs[ids["build"]]) == [ids["verify"]]
    assert jobs[ids["build"]].get("permissions", doc["permissions"]) == {"contents": "read"}
    assert jobs[ids["public"]]["with"]["scope"] == "full"


@pytest.mark.parametrize("role", ["validate", "public"])
@pytest.mark.parametrize("bad", ["failure", "cancelled", "skipped", "", "timed_out", "neutral"])
@pytest.mark.parametrize("target", ["none", "pypi", "testpypi"])
def test_actual_ci_non_success_does_not_block_build_but_blocks_all_writes(role, bad, target):
    doc = workflow()
    ids = roles(doc)
    outcomes = graph_outcomes(doc, context(target=target, outcomes={ids[role]: bad}))
    assert outcomes[ids["verify"]] == "success"
    assert outcomes[ids["build"]] == "success"
    assert outcomes[ids[role]] == bad
    if role == "validate":
        assert outcomes[ids["public"]] == "skipped"
    assert outcomes[ids["publish"]] == outcomes[ids["release"]] == "skipped"


@pytest.mark.parametrize("role", ["verify", "build", "release", "publish"])
@pytest.mark.parametrize("bad", ["failure", "cancelled", "skipped", "", "timed_out", "neutral"])
def test_actual_dag_propagates_verify_build_and_publisher_failures(role, bad):
    doc = workflow()
    ids = roles(doc)
    outcomes = graph_outcomes(doc, context(outcomes={ids[role]: bad}))
    assert outcomes[ids[role]] == bad
    if role != "publish":
        assert outcomes[ids["publish"]] == "skipped"
    if role not in ("release", "publish"):
        assert outcomes[ids["release"]] == "skipped"
    if role == "verify":
        assert all(outcomes[ids[key]] == "skipped" for key in ("validate", "public", "build", "publish"))
    elif role == "build":
        assert outcomes[ids["validate"]] == "success"
        assert outcomes[ids["public"]] == "skipped"
        assert outcomes[ids["publish"]] == "skipped"
    else:
        assert outcomes[ids["build"]] == outcomes[ids["public"]] == "success"
        if role == "publish":
            assert outcomes[ids["release"]] == "success", "PyPI failure leaves the already usable Release intact"


def test_actual_graph_fixture_rejects_unknown_ownership_and_cycles():
    doc = workflow()
    ids = roles(doc)
    with pytest.raises(AssertionError, match="actual job"):
        graph_outcomes(doc, context(outcomes={"not-an-actual-job": "success"}))
    unknown = copy.deepcopy(doc)
    unknown["jobs"][ids["build"]]["needs"].append("not-an-actual-job")
    with pytest.raises(AssertionError, match="unknown DAG prerequisite"):
        graph_outcomes(unknown, context())
    cycle = copy.deepcopy(doc)
    cycle["jobs"][ids["verify"]]["needs"] = [ids["release"]]
    with pytest.raises(AssertionError, match="cycle"):
        graph_outcomes(cycle, context())
    reversed_doc = dict(doc, jobs=dict(reversed(list(doc["jobs"].items()))))
    assert graph_outcomes(reversed_doc, context()) == graph_outcomes(doc, context())


@pytest.mark.parametrize("target", ["none", "pypi", "testpypi"])
def test_validate_only_target_skips_only_writes_not_full_validation(target):
    doc = workflow()
    ids = roles(doc)
    outcomes = {key: "success" for key in doc["jobs"]}
    actual = graph_outcomes(doc, context(target=target))
    for role in ("validate", "public", "build"):
        assert runnable(doc["jobs"][ids[role]], context(target=target, outcomes=outcomes))
        assert actual[ids[role]] == "success"
    for role in ("publish", "release"):
        assert runnable(doc["jobs"][ids[role]], context(target=target, outcomes=outcomes)) is (target != "none")
        assert actual[ids[role]] == ("skipped" if target == "none" else "success")


def test_all_actual_actions_are_sha_pinned_and_inputs_are_env_only():
    doc = workflow()
    raw = json.dumps(doc)
    assert "secrets." not in raw
    assert "TESTED_RUN_ID" not in raw and "tested_run" not in raw.lower()
    for job in doc["jobs"].values():
        assert not job.get("continue-on-error", False)
        assert "secrets" not in job and not job.get("env")
        for step in job.get("steps", []):
            assert not step.get("continue-on-error", False)
            if "uses" in step:
                assert re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}", step["uses"])
            assert "${{" not in step.get("run", ""), "expression injection into executable script"
            for key, value in step.get("env", {}).items():
                if "github.token" in str(value):
                    assert key == "GH_TOKEN", "token must be scoped solely to verifier step GH_TOKEN"
    ids = roles(doc)
    for role in ("validate", "public"):
        assert "github.token" not in json.dumps(doc["jobs"][ids[role]])
    for step in steps(doc, "build"):
        if "github.token" in json.dumps(step):
            assert step["run"] == "python -I trusted-tools/scripts/release-gate.py --mode recheck"
        else:
            assert "GH_TOKEN" not in step.get("env", {})


def test_fixed_current_run_artifact_id_is_only_package_transport():
    doc = workflow()
    ids = roles(doc)
    build = doc["jobs"][ids["build"]]
    upload = next(s for s in build["steps"] if "upload-artifact@" in s.get("uses", ""))
    assert "${{ github.run_id }}" in upload["with"]["name"]
    assert "${{ github.run_attempt }}" in upload["with"]["name"]
    assert upload["with"]["if-no-files-found"] == "error"
    output = build["outputs"]["artifact_id"]
    assert output == "${{ steps." + upload["id"] + ".outputs.artifact-id }}"
    for role in ("publish", "release"):
        downloads = [s for s in steps(doc, role) if "download-artifact@" in s.get("uses", "")]
        assert len(downloads) == (2 if role == "release" else 1)
        options = downloads[0]["with"]
        assert options["artifact-ids"] == "${{ needs." + ids["build"] + ".outputs.artifact_id }}"
        assert options["path"] == "dist"
        assert set(options) <= {"artifact-ids", "path", "merge-multiple"}
        assert not any(key in options for key in ("name", "pattern", "run-id", "github-token", "repository"))


def test_privileged_jobs_never_checkout_install_test_build_or_execute_app_source():
    doc = workflow()
    ids = roles(doc)
    publish = doc["jobs"][ids["publish"]]
    release = doc["jobs"][ids["release"]]
    assert publish["permissions"] == {"contents": "read", "id-token": "write"}
    assert release["permissions"] == {"contents": "write"}
    assert any(s.get("uses", "").startswith("pypa/gh-action-pypi-publish@") for s in publish["steps"])
    for role in ("publish", "release"):
        for step in steps(doc, role):
            action = step.get("uses", "")
            assert not any(word in action for word in ("setup-python@", "setup-node@", "setup-java@"))
            if action.startswith("actions/checkout@"):
                assert step["with"] == {"ref": "${{ github.sha }}", "path": "trusted-tools", "persist-credentials": False}
                assert not runnable(doc["jobs"][ids[role]], context(event="pull_request", outcomes={key: "success" for key in doc["jobs"]}))
            script = step.get("run", "")
            if step.get("shell") == "python":
                tree = ast.parse(script)
                imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
                allowed = {"__future__", "argparse", "json", "os", "re", "sys", "urllib", "pathlib", "typing", "email", "gzip", "hashlib", "io", "tarfile", "zipfile"}
                for node in imports:
                    modules = [node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
                    assert all(module.split(".")[0] in allowed for module in modules)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call):
                        name = ast.unparse(node.func)
                        assert name not in {"exec", "eval", "compile", "__import__"}
                        assert not name.startswith(("subprocess.", "os.system", "os.popen", "runpy."))
                        assert not name.endswith((".extractall", ".extract"))
            else:
                assert not re.search(r"\b(?:pip|pytest|twine|build)\b|pyproject|setup\.py", script.replace("bridge-build.json", "bridge-manifest.json"))
            if script and step.get("shell") != "python":
                for line in script.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("python "):
                        words = shlex.split(line)
                        assert words[:2] == ["python", "-I"]
                        assert words[2] in {"trusted-tools/scripts/release-gate.py", "trusted-tools/scripts/verify-release-packages.py", "trusted-tools/scripts/verify-bridge-assets.py"}
                    else:
                        assert role == "release" and line.startswith(('gh release create "$VERIFIED_TAG"', 'gh api --method PATCH "repos/$REPOSITORY/releases/$VERIFIED_RELEASE_ID" -F draft=false --silent'))
                        assert ("--verify-tag" in line and "--draft" in line) if line.startswith("gh release create") else line.endswith("-F draft=false --silent")
                        assert not re.search(r"--target|git\s+tag|curl|wget", line)
                        if line.startswith("gh api"):
                            assert line == 'gh api --method PATCH "repos/$REPOSITORY/releases/$VERIFIED_RELEASE_ID" -F draft=false --silent'
        assert inline_steps(doc, role)


def test_all_ci_aggregate_results_fail_closed_using_actual_needs():
    for filename in ("test.yml", "python-tests.yml"):
        doc = workflow(filename)
        aggregate = [job for job in doc["jobs"].values() if job.get("steps") and needs(job)]
        assert aggregate
        for job in aggregate:
            prerequisite = needs(job)
            check_steps = [s for s in job["steps"] if s.get("env")]
            assert check_steps
            mappings = {}
            for step in check_steps:
                for key, value in step["env"].items():
                    match = re.fullmatch(r"\$\{\{ needs\.([A-Za-z0-9_-]+)\.result \}\}", value)
                    assert match
                    mappings[key] = match[1]
                    # Parse the exact shell `test` command, without invoking a shell.
                    lines = [line.strip() for line in step["run"].splitlines() if line.strip()]
                    assert f'test "${key}" = success' in lines
                    assert all(re.fullmatch(r'test "\$[A-Z_]+" = success', line) for line in lines)
            assert set(mappings.values()) == set(prerequisite)
            for failed in prerequisite:
                for bad in ("failure", "cancelled", "skipped", "", "neutral"):
                    values = {p: (bad if p == failed else "success") for p in prerequisite}
                    assert not all(values[p] == "success" for p in mappings.values())
            assert all({p: "success" for p in prerequisite}[p] == "success" for p in mappings.values())


class Response:
    def __init__(self, value, *, url, status=200, headers=None, raw=None):
        self.body = json.dumps(value).encode() if raw is None else raw
        self.url, self.status, self.headers = url, status, headers or {}
        self.read_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def geturl(self):
        return self.url

    def read(self, size):
        assert 0 < size <= CAP + 1, "API must perform bounded reads"
        self.read_sizes.append(size)
        return self.body[:size]


class Transport:
    """No real urllib open is permitted, including alternate transport factories."""
    def __init__(self):
        self.routes = {"": {"full_name": REPO, "default_branch": "master"},
                       "/git/ref/heads/master": {"ref": "refs/heads/master", "object": {"type": "commit", "sha": HEAD}},
                       "/git/ref/tags/" + TAG: {"ref": "refs/tags/" + TAG, "object": {"type": "commit", "sha": SHA}}}
        self.calls, self.responses, self.factories = [], [], []
        self.changes, self.sequences = {}, {}

    def factory(self, *handlers):
        assert any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {} for h in handlers), "proxy bypass required"
        redirects = [h for h in handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
        assert redirects, "explicit deny-redirect handler required"
        for handler in redirects:
            with pytest.raises((RuntimeError, AssertionError, urllib.error.URLError)):
                handler.redirect_request(None, None, 302, "moved", {}, "https://evil.invalid/")
        self.factories.append(handlers)
        return self

    def open(self, request, timeout):
        assert timeout == 30 and request.get_method() == "GET"
        assert request.get_header("Authorization") == "Bearer " + TOKEN
        assert request.get_header("Accept") == "application/vnd.github+json"
        assert request.get_header("X-github-api-version") == "2022-11-28"
        base = "https://api.github.com/repos/" + REPO
        assert request.full_url.startswith(base)
        path = request.full_url[len(base):]
        assert path == "" or path.startswith("/")
        assert not any(char in path for char in "#\\\r\n")
        assert "?" not in path or path == '/releases?per_page=5' or re.fullmatch(r"/tags\?per_page=100&page=[1-9][0-9]*", path)
        assert not path.startswith("/actions/"), "historical run authorization forbidden"
        self.calls.append(path)
        if path in self.sequences and self.sequences[path]:
            value = self.sequences[path].pop(0)
        elif path in self.routes:
            value = self.routes[path]
        else:
            raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, None)
        if isinstance(value, Exception):
            raise value
        response = Response(value, **dict({"url": request.full_url}, **self.changes.get(path, {})))
        self.responses.append(response)
        return response

    def annotate(self, depth):
        ids = [f"{i + 1:040x}" for i in range(depth)]
        self.routes["/git/ref/tags/" + TAG]["object"] = {"type": "tag", "sha": ids[0]}
        for i, identity in enumerate(ids):
            obj = {"type": "tag", "sha": ids[i + 1]} if i + 1 < depth else {"type": "commit", "sha": SHA}
            self.routes["/git/tags/" + identity] = {"sha": identity, "object": obj}
        return ids


@pytest.fixture
def transport(monkeypatch):
    fake = Transport()
    monkeypatch.setattr(urllib.request, "build_opener", fake.factory)
    def forbidden(*args, **kwargs):
        raise AssertionError("unpatched urllib transport: no network is allowed")
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    return fake


@pytest.fixture
def local_graph(monkeypatch):
    """Mock process boundary, not BFS: execute the actual trusted graph parser.

    No Git executable, fetch, hook, repository config or tag-source code runs.
    Only the fixed reviewed metadata commands receive fixture bytes.
    """
    fixture = SimpleNamespace(parents={HEAD: (OTHER,), OTHER: (SHA,), SHA: ()},
                              tags={TAG: (SHA, SHA)}, calls=[], shallow=False)
    def run(argv, **options):
        assert argv[:5] == ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull]
        assert options["shell"] is False and options["check"] is False
        assert options["timeout"] == 30 and options["capture_output"] is True
        assert options["stdin"] == subprocess.DEVNULL
        env = options["env"]
        assert env["GIT_NO_REPLACE_OBJECTS"] == env["GIT_NO_LAZY_FETCH"] == "1"
        assert env["GIT_TERMINAL_PROMPT"] == env["GIT_OPTIONAL_LOCKS"] == "0"
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert not any(key in env for key in ("GH_TOKEN", "GIT_DIR", "GIT_WORK_TREE", "PYTHONPATH"))
        args = tuple(argv[5:])
        fixture.calls.append(args)
        if args == ("rev-parse", "--is-shallow-repository"):
            text = "true" if fixture.shallow else "false"
        elif args == ("rev-parse", "--verify", "--end-of-options", "HEAD"):
            text = HEAD
        elif args[0] == "cat-file":
            assert args == ("cat-file", "-e", args[2])
            assert args[2].endswith("^{commit}") and args[2][:-9] in fixture.parents
            text = ""
        elif args[0] == "rev-list":
            assert args[1] == "--parents" and re.fullmatch(r"--max-count=[1-9][0-9]*", args[2])
            assert args[3] in fixture.parents and args[4:] == ("--",)
            text = "\n".join(" ".join((sha, *parents)) for sha, parents in fixture.parents.items())
        elif args[:3] == ("rev-parse", "--verify", "--end-of-options"):
            ref = args[3]
            peeled = ref.endswith("^{commit}")
            tag = ref[len("refs/tags/"):].removesuffix("^{commit}")
            assert ref.startswith("refs/tags/") and tag in fixture.tags
            text = fixture.tags[tag][int(peeled)]
        else:
            raise AssertionError("unreviewed Git operation: " + repr(args))
        return SimpleNamespace(returncode=0, stdout=(text + "\n").encode(), stderr=b"")
    monkeypatch.setattr(subprocess, "run", run)
    return fixture


def resolved_fixture(tmp_path, monkeypatch, *, branch="master", tag="", target="none"):
    step = resolve_step(workflow())
    values = {"${{ github.token }}": TOKEN, "${{ github.repository }}": REPO,
              "${{ github.event_name }}": "workflow_dispatch", "${{ github.ref }}": "refs/heads/master",
              "${{ github.sha }}": HEAD, "${{ inputs.release_tag }}": tag,
              "${{ inputs.target_branch || 'master' }}": branch or "master",
              "${{ inputs.publish_target }}": target}
    env = {key: values[value] for key, value in step["env"].items()}
    assert "EXPECTED_SHA" not in env
    for key in ("EXPECTED_SHA", "TARGET_BRANCH", "REQUESTED_TAG", "REQUESTED_TARGET"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    output = tmp_path / "resolution-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    module = load_tool("release-gate.py")
    assert module.main(["--mode", "resolve"]) == 0
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


def test_actual_default_resolve_uses_parent_edge_nearest_not_version_or_input_sha(tmp_path, monkeypatch, transport, local_graph):
    transport.routes["/tags?per_page=100&page=1"] = [{"name": TAG}, {"name": "v99.0.0"}, {"name": "not-a-version"}]
    transport.routes["/git/ref/tags/v99.0.0"] = {"ref": "refs/tags/v99.0.0", "object": {"type": "commit", "sha": SHA}}
    local_graph.parents = {HEAD: (OTHER, SHA), OTHER: () , SHA: ()}
    transport.routes["/git/ref/tags/" + TAG]["object"]["sha"] = OTHER
    local_graph.tags = {TAG: (OTHER, OTHER), "v99.0.0": (SHA, SHA)}
    # Same parent-edge distance is ambiguous, regardless of SemVer order.
    with pytest.raises(AssertionError):
        resolved_fixture(tmp_path, monkeypatch)
    assert not (tmp_path / "resolution-output").exists()
    local_graph.parents = {HEAD: (OTHER,), OTHER: (SHA,), SHA: ()}
    result = resolved_fixture(tmp_path, monkeypatch)
    assert result == {"sha": OTHER, "tag": TAG, "target": "none", "branch": "master", "head": HEAD}
    assert local_graph.calls and not any("not-a-version" in path for path in transport.calls)


@pytest.mark.parametrize("tag", ["", TAG])
def test_actual_feature_branch_resolve_then_recheck_never_rediscover(tmp_path, monkeypatch, transport, local_graph, tag):
    branch = "release/feature"
    path = "/git/ref/heads/" + urllib.parse.quote(branch, safe="")
    transport.routes[path] = {"ref": "refs/heads/" + branch, "object": {"type": "commit", "sha": HEAD}}
    transport.routes["/tags?per_page=100&page=1"] = [{"name": TAG}]
    result = resolved_fixture(tmp_path, monkeypatch, branch=branch, tag=tag)
    assert result == {"sha": SHA, "tag": TAG, "target": "none", "branch": branch, "head": HEAD}
    assert ("/tags?per_page=100&page=1" in transport.calls) is (tag == "")
    package_fixture(tmp_path, monkeypatch)
    transport.routes[path]["object"]["sha"] = OTHER
    transport.calls.clear()
    def forbidden(*args, **kwargs):
        raise AssertionError("recheck must not execute Git or rediscover branch/tags")
    monkeypatch.setattr(subprocess, "run", forbidden)
    for step in inline_steps(workflow(), "build"):
        assert exec_inline(step)["verified"] == {"sha": SHA, "tag": TAG, "target": "none"}
    assert path not in transport.calls
    assert not any(p.startswith("/tags?") for p in transport.calls)


@pytest.mark.parametrize("failure", ["shallow", "local-tag-mismatch", "non-ancestor"])
def test_actual_resolve_local_snapshot_failures_never_emit_outputs(tmp_path, monkeypatch, transport, local_graph, failure):
    transport.routes["/tags?per_page=100&page=1"] = [{"name": TAG}]
    if failure == "shallow":
        local_graph.shallow = True
    elif failure == "local-tag-mismatch":
        local_graph.tags[TAG] = (OTHER, SHA)
    else:
        local_graph.parents = {HEAD: (OTHER,), OTHER: ()}
    with pytest.raises(AssertionError):
        resolved_fixture(tmp_path, monkeypatch)
    assert not (tmp_path / "resolution-output").exists()


@pytest.mark.parametrize("role", ["build", "publish", "release"])
def test_actual_recheck_allows_proven_master_fast_forward_without_local_git(tmp_path, monkeypatch, transport, role):
    if role == "build":
        package_fixture(tmp_path, monkeypatch)
    else:
        build_fixture(tmp_path, monkeypatch)
    transport.routes["/git/ref/heads/master"]["object"]["sha"] = OTHER
    path = "/compare/" + HEAD + "..." + OTHER
    transport.routes[path] = {"status": "ahead", "ahead_by": 1, "behind_by": 0,
                              "base_commit": {"sha": HEAD}, "merge_base_commit": {"sha": HEAD}}
    def forbidden(*args, **kwargs):
        raise AssertionError("privileged recheck cannot execute Git")
    monkeypatch.setattr(subprocess, "run", forbidden)
    for step in inline_steps(workflow(), role):
        assert exec_inline(step)["verified"]["sha"] == SHA
    assert transport.calls.count(path) == 2
    assert not any(p.startswith("/tags?") for p in transport.calls)


@pytest.mark.parametrize("field,value", [("EXPECTED_SHA", ""), ("EXPECTED_SHA", "master"),
    ("EXPECTED_SHA", "A" * 40), ("EXPECTED_SHA", SHA + "\n"), ("REQUESTED_TAG", "")])
def test_recheck_requires_frozen_exact_sha_and_tag_without_api(tmp_path, monkeypatch, transport, field, value):
    env = {"GH_TOKEN": TOKEN, "REPOSITORY": REPO, "WORKFLOW_SHA": HEAD,
           "EVENT_NAME": "workflow_dispatch", "WORKFLOW_REF": "refs/heads/master",
           "EXPECTED_SHA": SHA, "REQUESTED_TAG": TAG, "REQUESTED_TARGET": "none"}
    env[field] = value
    with pytest.raises(RuntimeError):
        load_tool("release-gate.py").verify_release(env, "recheck")
    assert not transport.calls


def test_actual_override_selects_existing_older_ancestor_without_tag_enumeration(tmp_path, monkeypatch, transport, local_graph):
    transport.routes["/git/ref/tags/v0.1.0"] = {"ref": "refs/tags/v0.1.0", "object": {"type": "commit", "sha": SHA}}
    transport.routes["/git/ref/tags/" + TAG]["object"]["sha"] = OTHER
    local_graph.tags = {TAG: (OTHER, OTHER), "v0.1.0": (SHA, SHA)}
    result = resolved_fixture(tmp_path, monkeypatch, tag="v0.1.0")
    assert result["sha"] == SHA and result["tag"] == "v0.1.0"
    assert not any(p.startswith("/tags?") for p in transport.calls)


def package_fixture(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    dist = tmp_path / "dist"
    dist.mkdir()
    wheel = dist / "nonebot_plugin_onebot_luckperms-0.2.0-py3-none-any.whl"
    sdist = dist / "nonebot_plugin_onebot_luckperms-0.2.0.tar.gz"
    write_archives(wheel, sdist)
    env = {"GH_TOKEN": TOKEN, "REPOSITORY": REPO, "VERIFIED_TAG": TAG,
           "VERIFIED_SHA": SHA, "WORKFLOW_SHA": HEAD, "EVENT_NAME": "workflow_dispatch",
           "WORKFLOW_REF": "refs/heads/master", "GITHUB_API_URL": "https://api.github.com",
           "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
           "WHEEL_SHA": hashlib.sha256(wheel.read_bytes()).hexdigest(),
           "SDIST_SHA": hashlib.sha256(sdist.read_bytes()).hexdigest(),
           "GITHUB_OUTPUT": str(tmp_path / "output")}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return dist, env


def load_tool(filename):
    spec = importlib.util.spec_from_file_location("manual_release_" + filename.replace("-", "_").replace(".", "_"), ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def exec_inline(step, label="actual-trusted-tool"):
    """Execute actual reviewed workflow tool commands in-process, never shell out.

    Kept as the fixture entry point after the workflow deduplicated its inline
    gates into default-branch tools. Command/path/mode mismatches are failures.
    """
    namespace = {}
    for line in step["run"].splitlines():
        if not line.strip():
            continue
        words = shlex.split(line)
        assert words[:2] == ["python", "-I"]
        assert words[2] in {"trusted-tools/scripts/release-gate.py", "trusted-tools/scripts/verify-release-packages.py", "trusted-tools/scripts/verify-bridge-assets.py"}
        filename = words[2].rsplit("/", 1)[1]
        module = load_tool(filename)
        if filename == "release-gate.py":
            assert words[3:] == ["--mode", "recheck"]
            env = dict(os.environ, EXPECTED_SHA=os.environ["VERIFIED_SHA"],
                       REQUESTED_TAG=os.environ["VERIFIED_TAG"], REQUESTED_TARGET="none")
            namespace.update(MAX_METADATA_BYTES=module.MAX_METADATA_BYTES, MAX_TAG_DEPTH=module.MAX_TAG_DEPTH,
                             verified=module.verify_release(env, "recheck"))
        else:
            argv = words[3:]
            # The build workflow's source/dist location maps to temporary dist;
            # assertion below ensures only this fixed reviewed mapping is accepted.
            if "source/dist" in argv:
                assert argv == ["--mode", "create", "--directory", "source/dist"]
                argv = ["--mode", "create", "--directory", "dist"]
            assert module.main(argv) == 0
    return namespace


def write_archives(wheel, sdist, *, version="0.2.0", name="nonebot-plugin-onebot-luckperms", member=None, symlink=False):
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\n".encode()
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("nonebot_plugin_onebot_luckperms-0.2.0.dist-info/METADATA", metadata)
        if member:
            archive.writestr(member, b"not executed")
    with tarfile.open(sdist, "w:gz") as archive:
        item = tarfile.TarInfo("nonebot_plugin_onebot_luckperms-0.2.0/PKG-INFO")
        item.size = len(metadata)
        archive.addfile(item, io.BytesIO(metadata))
        if symlink:
            link = tarfile.TarInfo("nonebot_plugin_onebot_luckperms-0.2.0/link")
            link.type, link.linkname = tarfile.SYMTYPE, "../outside"
            archive.addfile(link)


def hash_step(document):
    build = document["jobs"][roles(document)["build"]]
    output = build["outputs"]["manifest_sha"]
    match = re.fullmatch(r"\$\{\{ steps\.([A-Za-z0-9_-]+)\.outputs\.manifest_sha \}\}", output)
    assert match, "manifest output must be bound to actual build step"
    return next(s for s in build["steps"] if s.get("id") == match[1])


def build_fixture(tmp_path, monkeypatch):
    dist, env = package_fixture(tmp_path, monkeypatch)
    exec_inline(hash_step(workflow()), "actual-build-manifest")
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert set(outputs) == {"wheel_sha", "sdist_sha", "manifest_sha"}
    for key, value in outputs.items():
        assert re.fullmatch(r"[0-9a-f]{64}", value)
        monkeypatch.setenv(key.upper(), value)
        env[key.upper()] = value
    bridge_fixture(tmp_path, monkeypatch)
    return dist, env


def rebind_manifest(dist, monkeypatch, *, change=None):
    packages = [p for p in dist.iterdir() if p.suffix == ".whl" or p.name.endswith(".tar.gz")]
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in packages}
    manifest = {"schema": 1, "sha": SHA, "tag": TAG, "files": hashes}
    manifest.update(change or {})
    data = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    (dist / "manifest.json").write_bytes(data)
    monkeypatch.setenv("MANIFEST_SHA", hashlib.sha256(data).hexdigest())
    for suffix, key in ((".whl", "WHEEL_SHA"), (".tar.gz", "SDIST_SHA")):
        monkeypatch.setenv(key, next(v for n, v in hashes.items() if n.endswith(suffix)))


@pytest.mark.parametrize("role", ["build", "publish", "release"])
@pytest.mark.parametrize("depth", [0, 1, 2, 10])
def test_actual_inline_api_accepts_lightweight_and_bounded_annotations(tmp_path, monkeypatch, transport, role, depth):
    if role == "build":
        package_fixture(tmp_path, monkeypatch)
    else:
        dist, env = build_fixture(tmp_path, monkeypatch)
        assert len(list(dist.iterdir())) == 3
        manifest = json.loads((dist / "manifest.json").read_text())
        assert manifest == {"schema": 1, "sha": SHA, "tag": TAG, "files": {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in dist.iterdir() if p.name != "manifest.json"}}
    if depth:
        transport.annotate(depth)
    for step in inline_steps(workflow(), role):
        ns = exec_inline(step)
        assert ns["MAX_METADATA_BYTES"] == CAP and ns["MAX_TAG_DEPTH"] == 10
        assert ns["verified"] == {"sha": SHA, "tag": TAG, "target": "none"}
    assert transport.factories and all(r.read_sizes == [CAP + 1] for r in transport.responses)
    assert transport.calls.count("/git/ref/tags/" + TAG) == 2
    assert sum(p.startswith("/git/tags/") for p in transport.calls) == depth * 2


@pytest.mark.parametrize("role", ["publish", "release"])
@pytest.mark.parametrize("attack", ["wheel-bytes", "sdist-bytes", "manifest-bytes", "extra-file", "missing-manifest", "package-symlink", "manifest-symlink", "manifest-sha", "wheel-sha", "sdist-sha", "wrong-sha", "wrong-tag", "wrong-schema", "extra-manifest-field", "version", "package-name", "zip-traversal", "tar-symlink"])
def test_actual_inline_package_and_manifest_tamper_is_denied(tmp_path, monkeypatch, transport, role, attack):
    dist, env = build_fixture(tmp_path, monkeypatch)
    wheel = next(dist.glob("*.whl"))
    sdist = next(dist.glob("*.tar.gz"))
    manifest = dist / "manifest.json"
    if attack in ("wheel-bytes", "sdist-bytes", "manifest-bytes"):
        target = {"wheel-bytes": wheel, "sdist-bytes": sdist, "manifest-bytes": manifest}[attack]
        target.write_bytes(target.read_bytes() + b"tampered")
    elif attack == "extra-file":
        (dist / "unreviewed.py").write_text("raise AssertionError('must not execute')")
    elif attack == "missing-manifest":
        manifest.unlink()
    elif attack in ("package-symlink", "manifest-symlink"):
        target = wheel if attack == "package-symlink" else manifest
        backup = tmp_path / "symlink-target"
        backup.write_bytes(target.read_bytes())
        target.unlink()
        # No skip: inability to create symlinks is a truthful failed test setup.
        target.symlink_to(backup)
    elif attack in ("manifest-sha", "wheel-sha", "sdist-sha"):
        monkeypatch.setenv(attack.replace("-", "_").upper(), "d" * 64)
    elif attack in ("wrong-sha", "wrong-tag", "wrong-schema", "extra-manifest-field"):
        changes = {"wrong-sha": {"sha": OTHER}, "wrong-tag": {"tag": "v0.2.1"},
                   "wrong-schema": {"schema": 2}, "extra-manifest-field": {"execute": "evil.py"}}
        rebind_manifest(dist, monkeypatch, change=changes[attack])
    else:
        options = {"version": {"version": "0.2.1"}, "package-name": {"name": "evil-project"},
                   "zip-traversal": {"member": "../escape.py"}, "tar-symlink": {"symlink": True}}
        write_archives(wheel, sdist, **options[attack])
        # Attacker can forge a self-consistent manifest; metadata/path checks still deny.
        rebind_manifest(dist, monkeypatch)
    for step in inline_steps(workflow(), role):
        with pytest.raises((AssertionError, RuntimeError, ValueError, OSError, zipfile.BadZipFile, tarfile.TarError)):
            exec_inline(step)


@pytest.mark.parametrize("role", ["build", "publish", "release"])
@pytest.mark.parametrize("attack", ["missing-tag", "moved-tag", "tag-ref", "default-branch", "repository", "workflow-head", "annotation-cycle", "depth-eleven", "annotation-identity", "annotation-drift", "ref-drift"])
def test_actual_inline_tag_provenance_and_race_fail_closed(tmp_path, monkeypatch, transport, role, attack):
    if role == "build":
        package_fixture(tmp_path, monkeypatch)
    else:
        build_fixture(tmp_path, monkeypatch)
    tag_path = "/git/ref/tags/" + TAG
    if attack == "missing-tag":
        del transport.routes[tag_path]
    elif attack == "moved-tag":
        transport.routes[tag_path]["object"]["sha"] = OTHER
    elif attack == "tag-ref":
        transport.routes[tag_path]["ref"] = "refs/heads/" + TAG
    elif attack == "default-branch":
        transport.routes[""]["default_branch"] = "main"
    elif attack == "repository":
        transport.routes[""]["full_name"] = "fork/project"
    elif attack == "workflow-head":
        transport.routes["/git/ref/heads/master"]["object"]["sha"] = OTHER
    elif attack == "ref-drift":
        original = copy.deepcopy(transport.routes[tag_path])
        transport.sequences[tag_path] = [original, dict(original, object={"type": "commit", "sha": OTHER})]
    else:
        ids = transport.annotate(11 if attack == "depth-eleven" else 2)
        last = "/git/tags/" + ids[-1]
        if attack == "annotation-cycle":
            transport.routes[last]["object"] = {"type": "tag", "sha": ids[0]}
        elif attack == "annotation-identity":
            transport.routes[last]["sha"] = OTHER
        elif attack == "annotation-drift":
            original = copy.deepcopy(transport.routes[last])
            transport.sequences[last] = [original, dict(original, object={"type": "commit", "sha": OTHER})]
    for step in inline_steps(workflow(), role):
        with pytest.raises(RuntimeError):
            exec_inline(step)
    assert not any(p.startswith("/actions/") for p in transport.calls)


@pytest.mark.parametrize("role", ["build", "publish", "release"])
@pytest.mark.parametrize("change", [
    {"url": "https://evil.invalid/metadata"}, {"status": 302}, {"status": 403},
    {"headers": {"Content-Length": str(CAP + 1)}}, {"headers": {"Content-Length": "invalid"}},
    {"raw": b" " * (CAP + 1)}, {"raw": b"{"}, {"raw": b"\xff"}, {"raw": b"[]"},
    {"raw": b'{"full_name":"one","full_name":"two"}'},
])
def test_actual_inline_http_origin_redirect_and_metadata_caps(tmp_path, monkeypatch, transport, role, change):
    if role == "build":
        package_fixture(tmp_path, monkeypatch)
    else:
        build_fixture(tmp_path, monkeypatch)
    transport.changes[""] = change
    for step in inline_steps(workflow(), role):
        with pytest.raises(RuntimeError):
            exec_inline(step)
    assert transport.calls == [""]


@pytest.mark.parametrize("role", ["build", "publish", "release"])
@pytest.mark.parametrize("field,value", [("VERIFIED_TAG", "v0.2.0\nsha=" + OTHER), ("VERIFIED_TAG", "v0.2.0;echo injected"),
    ("VERIFIED_SHA", "master"), ("VERIFIED_SHA", "A" * 40), ("VERIFIED_SHA", SHA + "\n"),
    ("WORKFLOW_REF", "refs/tags/" + TAG), ("EVENT_NAME", "pull_request_target"),
    ("GITHUB_API_URL", "https://evil.invalid"), ("REPOSITORY", "owner/project?x=y"),
    ("GH_TOKEN", "value\nInjected: header")])
def test_actual_inline_env_injection_fails_before_api(tmp_path, monkeypatch, transport, role, field, value):
    if role == "build":
        package_fixture(tmp_path, monkeypatch)
    else:
        build_fixture(tmp_path, monkeypatch)
    monkeypatch.setenv(field, value)
    for step in inline_steps(workflow(), role):
        with pytest.raises(RuntimeError):
            exec_inline(step)
    assert not transport.calls


def test_guard_evaluator_rejects_known_false_greens_and_unknown_syntax():
    ctx = context(outcomes={"pre": "failure"})
    assert not expression("needs.pre.outputs.target != 'none'", ctx, ["pre"])
    assert expression("always()", ctx, ["pre"]), "counterexample shows always() alone bypasses failures"
    assert not expression("always() && needs.pre.result == 'success'", ctx, ["pre"])
    with pytest.raises(AssertionError):
        expression("contains(github.ref, 'master')", ctx, ["pre"])


def test_pypa_staging_moves_only_verified_packages_not_manifest(tmp_path, monkeypatch, transport):
    dist, env = build_fixture(tmp_path, monkeypatch)
    doc = workflow()
    publish_steps = steps(doc, "publish")
    gate_step = inline_steps(doc, "publish")[0]
    exec_inline(gate_step)
    action = next(s for s in publish_steps if s.get("uses", "").startswith("pypa/gh-action-pypi-publish@"))
    staging = publish_steps[publish_steps.index(action) - 1]
    assert staging["run"] == "python -I trusted-tools/scripts/verify-release-packages.py --mode stage --directory dist --stage-directory verified-packages"
    assert publish_steps.index(staging) > publish_steps.index(gate_step)
    exec_inline(staging)
    target = tmp_path / action["with"]["packages-dir"]
    assert sorted(p.suffix for p in target.iterdir()) == [".gz", ".whl"]
    assert [p.name for p in dist.iterdir()] == ["manifest.json"]


@pytest.mark.parametrize("limit", ["MAX_PACKAGE", "MAX_EXPANDED", "MAX_INFO"])
def test_actual_package_size_caps_reject_before_unbounded_parsing(tmp_path, monkeypatch, limit):
    dist, env = package_fixture(tmp_path, monkeypatch)
    module = load_tool("verify-release-packages.py")
    assert module.MAX_PACKAGE == 64 * 1024 * 1024
    assert module.MAX_EXPANDED == 128 * 1024 * 1024
    assert module.MAX_INFO == CAP
    # Lower the actual boundary for a tiny fixture, not a synthetic huge archive.
    monkeypatch.setattr(module, limit, 1)
    with pytest.raises(AssertionError):
        module.validate_packages(list(dist.iterdir()))
    assert not (dist / "manifest.json").exists()


@pytest.mark.parametrize("role", ["build", "publish", "release"])
@pytest.mark.parametrize("event,ref", [("push", "refs/heads/master"), ("pull_request", "refs/heads/master"),
    ("workflow_dispatch", "refs/tags/v0.2.0"), ("workflow_dispatch", "refs/heads/main")])
def test_every_source_or_privileged_checkout_is_job_guarded(role, event, ref):
    doc = workflow()
    job = doc["jobs"][roles(doc)[role]]
    assert not runnable(job, context(event=event, ref=ref, outcomes={key: "success" for key in doc["jobs"]}))


@pytest.mark.parametrize("filename", ["release-gate.py", "verify-release-packages.py", "verify-bridge-assets.py"])
def test_actual_trusted_tools_have_no_project_import_or_execution(filename):
    tree = ast.parse((ROOT / "scripts" / filename).read_text(encoding="utf-8"))
    allowed = {"__future__", "argparse", "json", "os", "re", "sys", "urllib", "pathlib", "typing", "stat", "email", "gzip", "hashlib", "io", "tarfile", "zipfile"}
    if filename == "release-gate.py":
        allowed |= {"collections", "subprocess"}
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [node.module] if isinstance(node, ast.ImportFrom) else [item.name for item in node.names]
            assert all(name.split(".")[0] in allowed for name in names)
        elif isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            assert name not in {"exec", "eval", "compile", "__import__"}
            assert not name.startswith(("os.system", "os.popen", "runpy."))
            if name.startswith("subprocess."):
                assert filename == "release-gate.py" and name == "subprocess.run"
                ancestor = parents.get(node)
                while ancestor is not None and not isinstance(ancestor, ast.FunctionDef):
                    ancestor = parents.get(ancestor)
                assert ancestor is not None and ancestor.name == "_run", "only reviewed metadata runner may spawn Git"
                assert isinstance(parents.get(ancestor), ast.ClassDef) and parents[ancestor].name == "LocalGitGraph"
                keywords = {keyword.arg: keyword.value for keyword in node.keywords}
                assert isinstance(keywords["shell"], ast.Constant) and keywords["shell"].value is False
                assert isinstance(node.args[0], ast.List) and isinstance(node.args[0].elts[0], ast.Constant)
                assert node.args[0].elts[0].value == "git"
            assert not name.endswith((".extractall", ".extract"))


def bridge_fixture(tmp_path, monkeypatch):
    root = tmp_path / 'bridge-assets'
    root.mkdir(exist_ok=True)
    profiles = {}
    for version in ('5.5.15', '5.5.93'):
        name = 'editor-bridge-lp-' + version + '.jar'
        data = ('fixture bridge ' + version).encode()
        (root / name).write_bytes(data)
        profiles[version] = {'file': name, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
    manifest = {'schema': 1, 'source_sha': SHA, 'source_sha256': 'e' * 64, 'profiles': profiles}
    (root / 'bridge-build.json').write_text(json.dumps(manifest), encoding='utf-8')
    output = tmp_path / 'bridge-output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    assert load_tool('verify-bridge-assets.py').main(['--mode', 'create', '--directory', str(root)]) == 0
    outputs = dict(line.split('=', 1) for line in output.read_text().splitlines())
    for key, value in outputs.items():
        monkeypatch.setenv(key.upper(), value)
    return root


def test_bridge_independent_producer_gate_positive(tmp_path, monkeypatch):
    package_fixture(tmp_path, monkeypatch)
    root = bridge_fixture(tmp_path, monkeypatch)
    module = load_tool('verify-bridge-assets.py')
    assert module.main(['--mode', 'recheck', '--directory', str(root)]) == 0


@pytest.mark.parametrize('attack', ['manifest-bytes', 'jar-bytes', 'self-auth', 'manifest-output', 'jar-output', 'size-output', 'source-sha', 'profile-name', 'extra-field', 'extra-file', 'missing-file', 'duplicate-json', 'manifest-size', 'jar-size', 'symlink'])
def test_bridge_gate_denies_tamper_and_self_authenticated_artifacts(tmp_path, monkeypatch, attack):
    package_fixture(tmp_path, monkeypatch)
    root = bridge_fixture(tmp_path, monkeypatch)
    manifest = root / 'bridge-build.json'
    jar = root / 'editor-bridge-lp-5.5.15.jar'
    module = load_tool('verify-bridge-assets.py')
    if attack == 'manifest-bytes':
        manifest.write_bytes(manifest.read_bytes() + b' ')
    elif attack == 'jar-bytes':
        jar.write_bytes(jar.read_bytes() + b'x')
    elif attack == 'self-auth':
        jar.write_bytes(b'forged artifact')
        data = json.loads(manifest.read_text())
        data['profiles']['5.5.15'].update(size=jar.stat().st_size, sha256=hashlib.sha256(jar.read_bytes()).hexdigest())
        manifest.write_text(json.dumps(data))
        # Forging a self-consistent artifact and rebinding only its manifest is insufficient.
        monkeypatch.setenv('BRIDGE_MANIFEST_SHA', hashlib.sha256(manifest.read_bytes()).hexdigest())
    elif attack in ('manifest-output', 'jar-output', 'size-output'):
        key = {'manifest-output': 'BRIDGE_MANIFEST_SHA', 'jar-output': 'BRIDGE_5_5_15_SHA', 'size-output': 'BRIDGE_5_5_15_SIZE'}[attack]
        monkeypatch.setenv(key, '1' if attack == 'size-output' else 'f' * 64)
    elif attack in ('source-sha', 'profile-name', 'extra-field'):
        data = json.loads(manifest.read_text())
        if attack == 'source-sha':
            data['source_sha'] = OTHER
        elif attack == 'profile-name':
            data['profiles']['5.5.15']['file'] = '../outside.jar'
        else:
            data['execute'] = 'source.py'
        manifest.write_text(json.dumps(data))
        monkeypatch.setenv('BRIDGE_MANIFEST_SHA', hashlib.sha256(manifest.read_bytes()).hexdigest())
    elif attack == 'extra-file':
        (root / 'untrusted.py').write_text('raise AssertionError("never execute")')
    elif attack == 'missing-file':
        jar.unlink()
    elif attack == 'duplicate-json':
        manifest.write_bytes(b'{"schema":1,"schema":1}')
        monkeypatch.setenv('BRIDGE_MANIFEST_SHA', hashlib.sha256(manifest.read_bytes()).hexdigest())
    elif attack == 'manifest-size':
        monkeypatch.setattr(module, 'MAX_METADATA', 1)
    elif attack == 'jar-size':
        monkeypatch.setattr(module, 'MAX_JAR', 1)
    else:
        target = tmp_path / 'outside'
        target.write_bytes(jar.read_bytes())
        jar.unlink()
        jar.symlink_to(target)
    with pytest.raises((RuntimeError, OSError, ValueError)):
        module.main(['--mode', 'recheck', '--directory', str(root)])


@pytest.mark.parametrize('member', ['nonebot_plugin_onebot_luckperms/standalone/resources/editor-bridge-lp-5.5.93.jar', 'JAVA/Bridge.JAR', 'JAVA/Bridge.class', 'nonebot_plugin_onebot_luckperms/standalone/resources/bridges.json'])
def test_python_distributions_cannot_ship_bridge_jars(tmp_path, monkeypatch, member):
    dist, _ = package_fixture(tmp_path, monkeypatch)
    wheel, sdist = next(dist.glob('*.whl')), next(dist.glob('*.tar.gz'))
    write_archives(wheel, sdist, member=member)
    with pytest.raises(AssertionError, match='embed JAR'):
        load_tool('verify-release-packages.py').validate_packages(list(dist.iterdir()))
    write_archives(wheel, sdist)
    with tarfile.open(sdist, 'w:gz') as archive:
        metadata = b'Metadata-Version: 2.1\nName: nonebot-plugin-onebot-luckperms\nVersion: 0.2.0\n\n'
        entry = tarfile.TarInfo('nonebot_plugin_onebot_luckperms-0.2.0/PKG-INFO')
        entry.size = len(metadata)
        archive.addfile(entry, io.BytesIO(metadata))
        entry = tarfile.TarInfo('nonebot_plugin_onebot_luckperms-0.2.0/' + member)
        entry.size = 1
        archive.addfile(entry, io.BytesIO(b'x'))
    with pytest.raises(AssertionError, match='embed JAR'):
        load_tool('verify-release-packages.py').validate_packages(list(dist.iterdir()))


def release_metadata(root, dist, *, draft):
    assets = []
    for index, path in enumerate(list(root.iterdir()) + list(dist.iterdir()), 1):
        assets.append({'id': index, 'name': path.name, 'state': 'uploaded', 'size': path.stat().st_size,
                       'digest': 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest(),
                       'browser_download_url': 'https://github.com/' + REPO + '/releases/download/' + TAG + '/' + path.name})
    if draft:
        for asset in assets:
            asset['browser_download_url'] = asset['browser_download_url'].replace('/download/' + TAG + '/', '/download/untagged-ab1234/')
    return {'id': 10, 'tag_name': TAG, 'draft': draft, 'prerelease': False, 'assets': assets}


@pytest.mark.parametrize('draft', [True, False])
@pytest.mark.parametrize('attack', [None, 'missing-bridge', 'extra-asset', 'duplicate-name', 'duplicate-id', 'not-uploaded', 'missing-digest', 'wrong-digest', 'wrong-size', 'wrong-url', 'wrong-tag', 'wrong-id', 'wrong-draft', 'prerelease', 'redirect', 'origin', 'metadata-size'])
def test_actual_release_api_requires_complete_uploaded_independent_digest_assets(tmp_path, monkeypatch, transport, draft, attack):
    dist, _ = build_fixture(tmp_path, monkeypatch)
    root = tmp_path / 'bridge-assets'
    path = '/releases/10' if draft else '/releases/tags/' + TAG
    monkeypatch.setenv('VERIFIED_RELEASE_ID', '10')
    data = release_metadata(root, dist, draft=draft)
    if attack == 'missing-bridge':
        data['assets'].pop(0)
    elif attack == 'extra-asset':
        data['assets'].append(dict(data['assets'][0], name='unexpected.jar', id=42))
    elif attack == 'duplicate-name':
        data['assets'][1]['name'] = data['assets'][0]['name']
    elif attack == 'duplicate-id':
        data['assets'][1]['id'] = data['assets'][0]['id']
    elif attack in ('not-uploaded', 'missing-digest', 'wrong-digest', 'wrong-size', 'wrong-url'):
        field, value = {'not-uploaded': ('state', 'new'), 'missing-digest': ('digest', None), 'wrong-digest': ('digest', 'sha256:' + 'f' * 64), 'wrong-size': ('size', 1), 'wrong-url': ('browser_download_url', 'https://evil.invalid/asset')}[attack]
        data['assets'][0][field] = value
    elif attack == 'wrong-tag':
        data['tag_name'] = 'v0.2.1'
    elif attack == 'wrong-id':
        data['id'] = 11
    elif attack == 'wrong-draft':
        data['draft'] = not draft
    elif attack == 'prerelease':
        data['prerelease'] = True
    elif attack == 'redirect':
        transport.changes[path] = {'status': 302}
    elif attack == 'origin':
        transport.changes[path] = {'url': 'https://evil.invalid/metadata'}
    elif attack == 'metadata-size':
        transport.changes[path] = {'raw': b' ' * (CAP + 1)}
    transport.routes[path] = data
    args = ['--mode', 'release-draft' if draft else 'release-public', '--directory', str(root), '--package-directory', str(dist)]
    if attack is None:
        assert load_tool('verify-bridge-assets.py').main(args) == 0
    else:
        with pytest.raises((RuntimeError, ValueError)):
            load_tool('verify-bridge-assets.py').main(args)
    assert transport.calls == [path]
    assert transport.responses[0].read_sizes in ([CAP + 1], [])


@pytest.mark.parametrize('attack', [None, 'missing', 'duplicate', 'published', 'invalid-id', 'wrong-tag', 'foreign-url'])
def test_draft_identity_binds_this_creation_even_with_same_tag_drafts(tmp_path, monkeypatch, transport, attack):
    build_fixture(tmp_path, monkeypatch)
    path = '/releases?per_page=5'
    created = 'https://github.com/' + REPO + '/releases/tag/untagged-ab1234'
    data = [{'id': 10, 'tag_name': TAG, 'draft': True, 'prerelease': False, 'html_url': created},
            {'id': 11, 'tag_name': TAG, 'draft': True, 'prerelease': False,
             'html_url': 'https://github.com/' + REPO + '/releases/tag/untagged-cd5678'}]
    if attack == 'missing': data.pop(0)
    elif attack == 'duplicate': data.append(dict(data[0], id=12))
    elif attack == 'published': data[0]['draft'] = False
    elif attack == 'invalid-id': data[0]['id'] = True
    elif attack == 'wrong-tag': data[0]['tag_name'] = 'v9.0.0'
    elif attack == 'foreign-url': created = 'https://evil.invalid/releases/tag/untagged-ab1234'
    transport.routes[path] = data
    output = tmp_path / 'draft-output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    url_file = tmp_path / 'creation-url'
    url_file.write_text(created + '\n', encoding='ascii')
    module = load_tool('verify-bridge-assets.py')
    args = ['--mode', 'draft-identity', '--directory', str(tmp_path), '--created-url-file', str(url_file)]
    if attack is None:
        assert module.main(args) == 0
        assert output.read_text() == 'release_id=10\n'
    else:
        with pytest.raises(RuntimeError): module.main(args)
        assert not output.exists()
    assert transport.calls == ([] if attack == 'foreign-url' else [path])


def test_release_order_and_separate_bridge_transport_are_explicit():
    doc = workflow()
    jobs, ids = doc['jobs'], roles(doc)
    build = jobs[ids['build']]
    uploads = [s for s in build['steps'] if 'upload-artifact@' in s.get('uses', '')]
    assert len(uploads) == 2
    bridge = next(s for s in uploads if s['id'] == 'bridge_artifact')
    assert bridge['with']['path'] == 'source/java-editor-bridge/target/release-assets/*'
    assert build['outputs']['bridge_artifact_id'] == '${{ steps.bridge_artifact.outputs.artifact-id }}'
    assert build['outputs']['bridge_artifact_digest'] == '${{ steps.bridge_artifact.outputs.artifact-digest }}'
    release = jobs[ids['release']]
    downloads = [s for s in release['steps'] if 'download-artifact@' in s.get('uses', '')]
    assert downloads[1]['with']['artifact-ids'] == '${{ needs.build.outputs.bridge_artifact_id }}'
    assert downloads[1]['with']['path'] == 'bridge-assets'
    commands = [s.get('run', '') for s in release['steps']]
    create = next(i for i, text in enumerate(commands) if text.startswith('gh release create'))
    draft = next(i for i, text in enumerate(commands) if '--mode release-draft ' in text)
    edit = next(i for i, text in enumerate(commands) if 'gh api --method PATCH "repos/$REPOSITORY/releases/$VERIFIED_RELEASE_ID" -F draft=false --silent' in text)
    public = next(i for i, text in enumerate(commands) if '--mode release-public ' in text)
    identities = [(i, step) for i, step in enumerate(release['steps']) if step.get('id') == 'draft_identity']
    assert len(identities) == 1
    identity, step = identities[0]
    assert create < identity < draft < edit < public
    assert step['run'] == 'python -I trusted-tools/scripts/verify-bridge-assets.py --mode draft-identity --directory bridge-assets --created-url-file created-release-url.txt'
    assert commands[create].endswith('> created-release-url.txt')
    assert 'VERIFIED_RELEASE_ID' not in step['env']
    for index in (draft, edit, public):
        assert release['steps'][index]['env']['VERIFIED_RELEASE_ID'] == '${{ steps.draft_identity.outputs.release_id }}'
    assert 'gh release delete' not in json.dumps(doc)
    assert commands[edit].splitlines() == ['python -I trusted-tools/scripts/release-gate.py --mode recheck', 'gh api --method PATCH "repos/$REPOSITORY/releases/$VERIFIED_RELEASE_ID" -F draft=false --silent']
    assert 'bridge-assets/*.jar' in commands[create] and '--draft --verify-tag' in commands[create]
    assert '--clobber' not in json.dumps(doc)
    assert ids['release'] in needs(jobs[ids['publish']])


@pytest.mark.parametrize('field,value', [('source_sha256', 'x' * 64), ('source_sha256', None), ('schema', True), ('source_sha', 'A' * 40), ('source_sha', SHA + '\n')])
def test_bridge_manifest_schema_and_source_proof_are_exact(tmp_path, monkeypatch, field, value):
    package_fixture(tmp_path, monkeypatch)
    root = bridge_fixture(tmp_path, monkeypatch)
    path = root / 'bridge-build.json'
    data = json.loads(path.read_text())
    data[field] = value
    path.write_text(json.dumps(data))
    monkeypatch.setenv('BRIDGE_MANIFEST_SHA', hashlib.sha256(path.read_bytes()).hexdigest())
    with pytest.raises(RuntimeError):
        load_tool('verify-bridge-assets.py').main(['--mode', 'recheck', '--directory', str(root)])


def test_bridge_gate_size_contract_matches_installed_runtime():
    assert load_tool('verify-bridge-assets.py').MAX_JAR == 8 * 1024 * 1024


@pytest.mark.parametrize('attack', [None, 'moved-tag', 'missing-tag', 'ref-drift', 'annotation-drift', 'default-branch', 'repository', 'api-origin', 'api-too-large'])
def test_actual_pre_publish_draft_tag_recheck_denies_upload_window_drift(tmp_path, monkeypatch, transport, attack):
    build_fixture(tmp_path, monkeypatch)
    step = next(s for s in steps(workflow(), 'release') if s.get('name') == 'Publish only the complete verified draft')
    lines = step['run'].splitlines()
    assert lines == ['python -I trusted-tools/scripts/release-gate.py --mode recheck', 'gh api --method PATCH "repos/$REPOSITORY/releases/$VERIFIED_RELEASE_ID" -F draft=false --silent']
    assert step['env']['EXPECTED_SHA'] == '${{ needs.verify.outputs.sha }}'
    assert step['env']['REQUESTED_TAG'] == '${{ needs.verify.outputs.tag }}'
    path = '/git/ref/tags/' + TAG
    if attack == 'moved-tag':
        transport.routes[path]['object']['sha'] = OTHER
    elif attack == 'missing-tag':
        del transport.routes[path]
    elif attack == 'ref-drift':
        original = copy.deepcopy(transport.routes[path])
        transport.sequences[path] = [original, dict(original, object={'type': 'commit', 'sha': OTHER})]
    elif attack == 'annotation-drift':
        ids = transport.annotate(2)
        path = '/git/tags/' + ids[-1]
        original = copy.deepcopy(transport.routes[path])
        transport.sequences[path] = [original, dict(original, object={'type': 'commit', 'sha': OTHER})]
    elif attack == 'default-branch':
        transport.routes['']['default_branch'] = 'main'
    elif attack == 'repository':
        transport.routes['']['full_name'] = 'fork/project'
    elif attack == 'api-origin':
        transport.changes[''] = {'url': 'https://evil.invalid/metadata'}
    elif attack == 'api-too-large':
        transport.changes[''] = {'raw': b' ' * (CAP + 1)}
    gate = dict(step, run=lines[0])
    if attack is None:
        assert exec_inline(gate)['verified']['sha'] == SHA
    else:
        with pytest.raises(RuntimeError):
            exec_inline(gate)
    # We run only the actual data-only first command. The edit is never executed;
    # YAML shell's failure-stop semantics prohibit it when this recheck fails.
    assert not any(path.startswith('/releases/') for path in transport.calls)
