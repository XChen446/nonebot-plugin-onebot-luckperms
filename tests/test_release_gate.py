"""Run the actual publish verifier against deterministic, credential-free API fixtures."""
import json
import os
from pathlib import Path
import re
import urllib.parse
import urllib.request

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
OTHER = "b" * 40
REPO = "owner/project"


def workflow(name):
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


PYTHON_JOBS = [f"python-matrix / source-and-wheel-py{python}-pydantic{major}" for python, major in
               (("3.10", "1"), ("3.10", "2"), ("3.11", "2"),
                ("3.12", "2"), ("3.13", "2"), ("3.14", "2"), ("3.15", "2"))]
COMPAT_JOBS = [f"verified-luckperms-java-matrix / lp-{lp}-java-{java}"
               for lp in ("5.5.15", "5.5.93", "latest") for java in ("21", "25")]
GATE = "source-wheel-and-verified-backend-gate"
LOCAL_INTEGRATION = "required-owned-integration / owned-local-integration"


def successful_jobs():
    return [{"id": index, "run_id": 123, "run_attempt": 1, "name": name,
             "status": "completed", "conclusion": "success"}
            for index, name in enumerate(PYTHON_JOBS + COMPAT_JOBS + [GATE, LOCAL_INTEGRATION], 1)]


def verify(monkeypatch, tmp_path, *, manual=False, change=None, tags=None, env_change=None,
           jobs=None, pages=None, links=None, total=None, reread_change=None, calls=None,
           missing_run_fields=()):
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
    run = {"id": 123, "run_attempt": 1,
           "head_sha": SHA, "status": "completed", "conclusion": "success", "event": "push",
           "head_repository": {"full_name": REPO}, "workflow_id": 10,
           "path": ".github/workflows/test.yml", "head_branch": "v0.2.0; echo injected"}
    run.update(change or {})
    for field in missing_run_fields:
        del run[field]
    refs = tags if tags is not None else [{"ref": "refs/tags/v0.2.0", "object": {"type": "commit", "sha": SHA}}]

    records = successful_jobs() if jobs is None else jobs
    job_pages = [records] if pages is None else pages
    job_total = sum(map(len, job_pages)) if total is None else total
    requests = [] if calls is None else calls
    run_reads = 0

    class Response:
        def __init__(self, value, link=""):
            self.value = value
            self.headers = {"Link": link}
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return json.dumps(self.value).encode()

    def api(request, timeout):
        nonlocal run_reads
        assert timeout == 30
        assert request.get_header("Authorization") == "Bearer test-only"
        assert request.get_header("Accept") == "application/vnd.github+json"
        base = "https://api.github.com/repos/" + REPO
        assert request.full_url.startswith(base + "/")
        path = request.full_url.removeprefix(base)
        requests.append(path)
        if path == "/actions/runs/123":
            run_reads += 1
            return Response(run if run_reads == 1 else dict(run, **(reread_change or {})))
        if path.startswith("/actions/runs/123/jobs?"):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            page = int(query["page"][0])
            assert query == {"filter": ["latest"], "per_page": ["100"], "page": [str(page)]}
            assert path == f"/actions/runs/123/jobs?filter=latest&per_page=100&page={page}"
            items = job_pages[page - 1] if page <= len(job_pages) else []
            link = (links or {}).get(page, "")
            return Response({"total_count": job_total, "jobs": items}, link)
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
    {"workflow_id": 11}, {"path": ".github/workflows/other.yml"}, {"id": 456},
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
    job = workflow("python-tests.yml")["jobs"]["test"]
    rows = job["strategy"]["matrix"]["include"]
    combinations = {(row["python"], row["pydantic-major"]) for row in rows}
    assert ("3.10", "1") in combinations
    assert all((python, "2") in combinations for python in ("3.10", "3.11", "3.12", "3.13", "3.14", "3.15"))
    assert not any(row["python"] == "3.14" and row["pydantic-major"] == "1" for row in rows)
    assert len(rows) == len(combinations)
    scripts = "\n".join(step.get("run", "") for step in job["steps"])
    assert "python -m pytest tests/" in scripts
    assert "python scripts/test-installed.py" in scripts
    report = next(step for step in job["steps"] if "upload-artifact@" in step.get("uses", ""))
    assert "matrix.python" in report["with"]["name"]
    assert "matrix.pydantic-major" in report["with"]["name"]
    assert {job["name"] for job in successful_jobs() if job["name"] in PYTHON_JOBS} == {
        "python-matrix / " + job["name"].replace("${{ matrix.python }}", row["python"])
        .replace("${{ matrix.pydantic-major }}", row["pydantic-major"])
        for row in rows
    }
    root_jobs = workflow("test.yml")["jobs"]
    caller = root_jobs["compatibility"]
    assert caller["uses"] == "./.github/workflows/compatibility.yml"
    compat = workflow("compatibility.yml")["jobs"]["compatibility"]
    assert set(COMPAT_JOBS) == {
        caller["name"] + " / " + compat["name"].replace("${{ matrix.lp }}", lp)
        .replace("${{ matrix.java }}", java)
        for lp in compat["strategy"]["matrix"]["lp"]
        for java in compat["strategy"]["matrix"]["java"]
    }
    assert root_jobs["results"]["name"] == GATE
    assert set(root_jobs["results"]["needs"]) == {"test", "compatibility", "integration"}
    assert 'test "$COMPATIBILITY_RESULT" = success' in root_jobs["results"]["steps"][0]["run"]


@pytest.mark.parametrize("jobs", [[], successful_jobs()[:6], successful_jobs()[:-1]])
def test_manual_old_python_only_run_or_absent_gate_is_denied(monkeypatch, tmp_path, jobs):
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, manual=True, jobs=jobs)
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("manual", [False, True])
def test_old_four_lp_cells_cannot_authorize_six_cell_gate(monkeypatch, tmp_path, manual):
    old_green = [job for job in successful_jobs() if '/ lp-latest-' not in job['name']]
    assert len(old_green) == 7 + 4 + 2  # retain Python seven, root gate and required live gate
    with pytest.raises(AssertionError, match='missing or ambiguous required job'):
        verify(monkeypatch, tmp_path, manual=manual, jobs=old_green)
    assert not (tmp_path / 'output').exists()


@pytest.mark.parametrize('java', ['21', '25'])
def test_resolved_candidate_name_does_not_replace_literal_latest(monkeypatch, tmp_path, java):
    jobs = successful_jobs()
    next(job for job in jobs if job['name'] == f'verified-luckperms-java-matrix / lp-latest-java-{java}')['name'] = (
        f'verified-luckperms-java-matrix / lp-5.5.999-java-{java}')
    with pytest.raises(AssertionError, match='missing or ambiguous required job'):
        verify(monkeypatch, tmp_path, jobs=jobs)


@pytest.mark.parametrize("name", PYTHON_JOBS + COMPAT_JOBS + [GATE, LOCAL_INTEGRATION])
def test_every_required_job_must_exist(monkeypatch, tmp_path, name):
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, jobs=[j for j in successful_jobs() if j["name"] != name])


@pytest.mark.parametrize("conclusion", ["failure", "skipped", "cancelled", None])
@pytest.mark.parametrize("name", [PYTHON_JOBS[0], *COMPAT_JOBS, GATE])
def test_required_job_must_really_succeed(monkeypatch, tmp_path, name, conclusion):
    jobs = successful_jobs()
    next(j for j in jobs if j["name"] == name)["conclusion"] = conclusion
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, jobs=jobs)


@pytest.mark.parametrize("replacement", [
    "lp-5.5.15-java-21", "Fake / lp-5.5.15-java-21",
    "Fake / verified-luckperms-java-matrix / lp-5.5.15-java-21",
    "verified-luckperms-java-matrix / lp-5.5.15-java-21-Fake",
])
def test_compatibility_names_require_exact_trusted_caller(monkeypatch, tmp_path, replacement):
    jobs = successful_jobs()
    jobs[6]["name"] = replacement
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, jobs=jobs)


@pytest.mark.parametrize("change", [
    {"run_id": 456}, {"run_attempt": 2}, {"run_attempt": None},
    {"status": "in_progress"}, {"conclusion": "cancelled"},
])
def test_jobs_must_belong_to_same_completed_run_attempt(monkeypatch, tmp_path, change):
    jobs = successful_jobs()
    jobs[0].update(change)
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, jobs=jobs)


@pytest.mark.parametrize("field", ["run_id", "id", "name", "status", "conclusion"])
def test_missing_job_api_fields_fail_closed(monkeypatch, tmp_path, field):
    jobs = successful_jobs()
    del jobs[0][field]
    with pytest.raises(KeyError):
        verify(monkeypatch, tmp_path, jobs=jobs)


@pytest.mark.parametrize("attempt", [None, 0, -1, "1", True])
def test_run_requires_valid_current_attempt(monkeypatch, tmp_path, attempt):
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, change={"run_attempt": attempt})


@pytest.mark.parametrize("field", ["id", "run_attempt", "workflow_id", "status", "conclusion"])
def test_missing_run_api_fields_fail_closed(monkeypatch, tmp_path, field):
    with pytest.raises(KeyError):
        verify(monkeypatch, tmp_path, missing_run_fields=[field])


@pytest.mark.parametrize("change", [{"status": "in_progress"}, {"conclusion": "failure"},
                                   {"head_sha": OTHER}, {"run_attempt": 2}])
def test_rerun_during_job_verification_fails_closed(monkeypatch, tmp_path, change):
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, reread_change=change)


def test_optional_job_attempt_uses_latest_filter_and_run_recheck(monkeypatch, tmp_path):
    jobs = successful_jobs()
    for job in jobs:
        del job["run_attempt"]
    calls = []
    assert "target=pypi" in verify(monkeypatch, tmp_path, jobs=jobs, calls=calls)
    assert calls.count("/actions/runs/123") == 2
    assert "/actions/runs/123/jobs?filter=latest&per_page=100&page=1" in calls
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, jobs=jobs, reread_change={"run_attempt": 2})


def test_duplicate_job_identity_or_required_name_is_denied(monkeypatch, tmp_path):
    jobs = successful_jobs()
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, jobs=jobs + [jobs[0]])
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, jobs=jobs + [dict(jobs[0], id=1000)])


def filler_jobs(count):
    return [{"id": 1000 + index, "run_id": 123, "run_attempt": 1,
             "name": f"unrelated-{index}", "status": "completed", "conclusion": "success"}
            for index in range(count)]


def next_link(page):
    return (f'<https://api.github.com/repos/{REPO}/actions/runs/123/jobs'
            f'?filter=latest&per_page=100&page={page}>; rel="next"')


@pytest.mark.parametrize("use_link", [False, True])
def test_jobs_are_paginated_with_real_query_and_headers(monkeypatch, tmp_path, use_link):
    calls = []
    assert "target=pypi" in verify(monkeypatch, tmp_path,
        pages=[filler_jobs(100), successful_jobs()],
        links={1: next_link(2)} if use_link else {}, calls=calls)
    assert [path for path in calls if "/jobs?" in path] == [
        f"/actions/runs/123/jobs?filter=latest&per_page=100&page={page}" for page in (1, 2)]


def test_full_last_page_is_followed_by_empty_page(monkeypatch, tmp_path):
    calls = []
    jobs = successful_jobs() + filler_jobs(100 - len(successful_jobs()))
    assert "target=pypi" in verify(monkeypatch, tmp_path, jobs=jobs, calls=calls)
    assert "/actions/runs/123/jobs?filter=latest&per_page=100&page=2" in calls


def test_short_page_with_next_link_is_not_silently_truncated(monkeypatch, tmp_path):
    assert "target=pypi" in verify(monkeypatch, tmp_path,
        pages=[successful_jobs()[:6], successful_jobs()[6:]], links={1: next_link(2)})


@pytest.mark.parametrize("link", [
    next_link(3), next_link(2).replace("api.github.com", "evil.example"),
    next_link(2).replace("/runs/123/", "/runs/456/"),
    next_link(2).replace("filter=latest", "filter=all"),
    next_link(2).replace("per_page=100", "per_page=1"),
    next_link(2) + ", " + next_link(2),
])
def test_untrusted_or_invalid_next_links_fail_closed(monkeypatch, tmp_path, link):
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, links={1: link})


def test_incomplete_pages_and_empty_next_fail_closed(monkeypatch, tmp_path):
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, total=12)
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, jobs=[], links={1: next_link(2)})


def test_jobs_pagination_is_bounded(monkeypatch, tmp_path):
    pages = [filler_jobs(100) for _ in range(100)]
    for page, jobs in enumerate(pages):
        for index, job in enumerate(jobs):
            job["id"] = 1000 + page * 100 + index
    with pytest.raises(RuntimeError, match="jobs pagination limit exceeded"):
        verify(monkeypatch, tmp_path, pages=pages)


def test_manual_testpypi_target_is_preserved(monkeypatch, tmp_path):
    assert "target=testpypi" in verify(monkeypatch, tmp_path, manual=True,
                                      env_change={"REQUESTED_TARGET": "test PYPI"})


def test_manual_none_does_not_start_verifier():
    assert "inputs.publish_target != 'none'" in workflow("publish.yml")["jobs"]["verify"]["if"]
