"""Run the actual publish verifier against deterministic, credential-free API fixtures."""
import json
import os
from pathlib import Path
import re
import urllib.request

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
OTHER = "b" * 40
REPO = "owner/project"


def workflow(name):
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def verify(monkeypatch, tmp_path, *, manual=False, change=None, tags=None, env_change=None):
    config = workflow("publish.yml")
    step = config["jobs"]["verify"]["steps"][0]
    output = tmp_path / "output"
    env = {
        "GH_TOKEN": "test-only", "REPOSITORY": REPO, "RUN_ID": "123",
        "EXPECTED_SHA": SHA, "EVENT_NAME": "workflow_dispatch" if manual else "workflow_run",
        "REQUESTED_TAG": "v0.2.0", "REQUESTED_TARGET": "PYPI", "GITHUB_OUTPUT": str(output),
    }
    env.update(env_change or {})
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    run = {"head_sha": SHA, "status": "completed", "conclusion": "success", "event": "push",
           "head_repository": {"full_name": REPO}, "workflow_id": 10,
           "path": ".github/workflows/test.yml", "head_branch": "v0.2.0; echo injected"}
    run.update(change or {})
    refs = tags if tags is not None else [{"ref": "refs/tags/v0.2.0", "object": {"type": "commit", "sha": SHA}}]

    class Response:
        def __init__(self, value):
            self.value = value
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return json.dumps(self.value).encode()

    def api(request, timeout):
        assert timeout == 30
        path = request.full_url.removeprefix("https://api.github.com/repos/" + REPO)
        if path == "/actions/runs/123":
            return Response(run)
        if path == "/actions/workflows/test.yml":
            return Response({"id": 10})
        if path.startswith("/git/matching-refs/tags/v?"):
            return Response(refs)
        if path == "/git/ref/tags/v0.2.0":
            return Response(refs[0])
        if path == "/git/tags/" + OTHER:
            return Response({"object": {"type": "commit", "sha": SHA}})
        raise AssertionError("unexpected API path: " + path)

    monkeypatch.setattr(urllib.request, "urlopen", api)
    exec(compile(step["run"], "publish-verifier", "exec"), {})
    return output.read_text() if output.exists() else ""


@pytest.mark.parametrize("manual", [False, True])
def test_release_gate_accepts_only_tested_commit(monkeypatch, tmp_path, manual):
    result = verify(monkeypatch, tmp_path, manual=manual)
    assert "sha=" + SHA in result
    assert "tag=v0.2.0" in result
    assert "target=pypi" in result


@pytest.mark.parametrize("change", [
    {"head_sha": OTHER}, {"status": "in_progress"}, {"conclusion": "failure"},
    {"conclusion": "skipped"}, {"event": "pull_request"},
    {"head_repository": {"full_name": "fork/project"}},
    {"workflow_id": 11}, {"path": ".github/workflows/other.yml"},
])
def test_release_gate_rejects_untrusted_run(monkeypatch, tmp_path, change):
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, change=change)


@pytest.mark.parametrize("env_change", [
    {"RUN_ID": "123;bad"}, {"EXPECTED_SHA": "main"},
    {"REQUESTED_TAG": "v0.2.0\nsha=" + OTHER}, {"REQUESTED_TARGET": "other"},
])
def test_manual_release_cannot_inject_or_bypass(monkeypatch, tmp_path, env_change):
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, manual=True, env_change=env_change)


def test_manual_tag_must_match_tested_commit(monkeypatch, tmp_path):
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, manual=True, tags=[{
            "ref": "refs/tags/v0.2.0", "object": {"type": "commit", "sha": OTHER}}])


def test_annotated_release_tag_is_resolved(monkeypatch, tmp_path):
    assert "sha=" + SHA in verify(monkeypatch, tmp_path, tags=[{
        "ref": "refs/tags/v0.2.0", "object": {"type": "tag", "sha": OTHER}}])


def test_ordinary_push_does_not_publish(monkeypatch, tmp_path):
    with pytest.raises(SystemExit) as exc:
        verify(monkeypatch, tmp_path, tags=[])
    assert exc.value.code == 0
    assert not (tmp_path / "output").exists()


def test_action_pins_and_minimal_permissions():
    for name in ("test.yml", "pr.yml", "publish.yml"):
        config = workflow(name)
        assert "checks" not in config.get("permissions", {})
        for job in config["jobs"].values():
            for step in job.get("steps", []):
                action = step.get("uses", "")
                if action:
                    assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", action), action
    publish = workflow("publish.yml")["jobs"]
    checkout = publish["publish"]["steps"][0]
    assert checkout["with"]["ref"] == "${{ needs.verify.outputs.sha }}"
    assert checkout["with"]["persist-credentials"] is False
    assert "id-token" not in publish["verify"].get("permissions", {})


def test_compatibility_matrix_and_wheel_gate():
    job = workflow("test.yml")["jobs"]["test"]
    rows = job["strategy"]["matrix"]["include"]
    combinations = {(row["python"], row["pydantic-major"]) for row in rows}
    assert ("3.10", "1") in combinations
    assert all((python, "2") in combinations for python in ("3.10", "3.11", "3.12", "3.13", "3.14"))
    assert not any(row["python"] == "3.14" and row["pydantic-major"] == "1" for row in rows)
    assert len(rows) == len(combinations)
    scripts = "\n".join(step.get("run", "") for step in job["steps"])
    assert "python -m pytest tests/" in scripts
    assert "python scripts/test-installed.py" in scripts
    report = next(step for step in job["steps"] if "upload-artifact@" in step.get("uses", ""))
    assert "matrix.python" in report["with"]["name"]
    assert "matrix.pydantic-major" in report["with"]["name"]
