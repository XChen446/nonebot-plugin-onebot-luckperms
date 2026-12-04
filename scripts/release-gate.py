#!/usr/bin/env python3
"""Read-only, fail-closed release-tag resolution for a trusted manual workflow.

Run this file from the workflow's trusted master commit, never from tag source
in a privileged job. Resolve requires a full-history trusted checkout; it freezes
TARGET_BRANCH (default master) HEAD and discovers the nearest legal ancestor tag
by shortest all-parent edge distance. REQUESTED_TAG may override with an older
ancestor tag. Recheck requires frozen REQUESTED_TAG and EXPECTED_SHA, never Git
or rediscovery. This gate does not authorize publishing by itself:
all required CI jobs must validate the returned SHA in this SAME workflow run.
Recheck the tag at build/publish boundaries; inspect source/wheel versions there.
No historical workflow run, job, artifact, checkout or release API is consulted.
"""
from __future__ import annotations

import argparse
from collections import deque
import subprocess
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Mapping

API_ROOT = "https://api.github.com"
MAX_METADATA_BYTES = 1024 * 1024
MAX_TAG_DEPTH = 10
MAX_TAG_LENGTH = 200
MAX_TAGS = 2000
TAG_PAGE_SIZE = 100
MAX_COMMITS = 10000
MAX_GIT_BYTES = 4 * 1024 * 1024
FIXED_DEFAULT_BRANCH = "master"
SHA_PATTERN = re.compile(r"[0-9a-f]{40}\Z")
REPO_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}\Z")
NUMBER = r"(?:0|[1-9][0-9]*)"
PRE_ID = r"(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
TAG_PATTERN = re.compile(
    rf"v{NUMBER}\.{NUMBER}\.{NUMBER}(?:-{PRE_ID}(?:\.{PRE_ID})*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?\Z"
)
TARGETS = {"none": "none", "PYPI": "pypi", "testPYPI": "testpypi", "testPyPI": "testpypi"}


class GateError(RuntimeError):
    """A safe diagnostic: never include credentials or raw API response text."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise GateError(message)


def exact_sha(value: object, label: str) -> str:
    require(isinstance(value, str) and SHA_PATTERN.fullmatch(value) is not None,
            label + " must be an exact lowercase 40-character commit SHA")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise GateError("GitHub API redirects are forbidden")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON metadata field")
        result[key] = value
    return result


class GitHubAPI:
    """Only fixed-origin GETs, no proxies, redirects, unbounded reads or logs."""

    def __init__(self, repository: str, token: str):
        require(REPO_PATTERN.fullmatch(repository) is not None, "invalid repository")
        require(bool(token) and "\r" not in token and "\n" not in token, "a valid read-only API token is required")
        self.base = API_ROOT + "/repos/" + repository
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def get(self, path: str, *, tag_page: int | None = None):
        # Paths are generated locally. API object URLs and Link headers are never followed.
        require(path == "" or (path.startswith("/") and not any(c in path for c in "?#\\\r\n")),
                "invalid API path")
        require(tag_page is None or (path == "/tags" and type(tag_page) is int
                and 1 <= tag_page <= MAX_TAGS // TAG_PAGE_SIZE + 1), "invalid tag page")
        url = self.base + path
        if tag_page is not None:
            # The sole query exception: generated bounded integers, never Link URLs
            # or caller-provided query text.
            url += f"?per_page={TAG_PAGE_SIZE}&page={tag_page}"
        request = urllib.request.Request(url, method="GET", headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "release-gate",
        })
        try:
            with self.opener.open(request, timeout=30) as response:
                require(response.geturl() == url, "GitHub API response URL changed")
                require(response.status == 200, "GitHub API did not return success")
                length = response.headers.get("Content-Length")
                if length is not None:
                    require(re.fullmatch(r"[0-9]+", length) is not None and int(length) <= MAX_METADATA_BYTES,
                            "API metadata size exceeds limit")
                body = response.read(MAX_METADATA_BYTES + 1)
                require(len(body) <= MAX_METADATA_BYTES, "API metadata size exceeds limit")
                value = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
                require(isinstance(value, list if tag_page is not None else dict),
                        "API metadata has an invalid container")
                return value
        except GateError:
            raise
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError, UnicodeError, RecursionError):
            # Do not print server error bodies, request headers or exceptions containing tokens.
            raise GateError("GitHub API request or metadata validation failed") from None


def git_object(value: object) -> tuple[str, str]:
    require(isinstance(value, dict), "missing Git object metadata")
    kind = value.get("type")
    require(kind in ("commit", "tag"), "tag must ultimately refer to a commit")
    return kind, exact_sha(value.get("sha"), "Git object SHA")


def trusted_context(api: GitHubAPI, repository: str, workflow_sha: str) -> None:
    metadata = api.get("")
    require(metadata.get("full_name") == repository, "repository provenance mismatch")
    require(metadata.get("default_branch") == FIXED_DEFAULT_BRANCH,
            "repository must retain the fixed master default branch")
    ref = api.get("/git/ref/heads/" + FIXED_DEFAULT_BRANCH)
    require(ref.get("ref") == "refs/heads/" + FIXED_DEFAULT_BRANCH, "default branch ref mismatch")
    kind, sha = git_object(ref.get("object"))
    require(kind == "commit", "trusted default branch must refer to a commit")
    if sha != workflow_sha:
        # A long-running dispatch may outlive a legitimate master fast-forward.
        # Compare uses only frozen full SHAs, never arbitrary URLs or source code.
        comparison = api.get("/compare/" + workflow_sha + "..." + sha)
        require(comparison.get("status") == "ahead"
                and type(comparison.get("ahead_by")) is int and comparison["ahead_by"] > 0
                and type(comparison.get("behind_by")) is int and comparison["behind_by"] == 0
                and isinstance(comparison.get("base_commit"), dict)
                and comparison["base_commit"].get("sha") == workflow_sha
                and isinstance(comparison.get("merge_base_commit"), dict)
                and comparison["merge_base_commit"].get("sha") == workflow_sha,
                "workflow SHA is not an ancestor of the trusted default-branch HEAD")
        require(branch_head(api, FIXED_DEFAULT_BRANCH) == sha,
                "trusted default branch moved during ancestry verification")


def resolve_tag(api: GitHubAPI, tag: str) -> tuple[str, tuple[tuple[str, str], ...]]:
    ref = api.get("/git/ref/tags/" + urllib.parse.quote(tag, safe=""))
    require(ref.get("ref") == "refs/tags/" + tag, "release tag ref mismatch")
    kind, sha = git_object(ref.get("object"))
    chain = [(kind, sha)]
    seen = set()
    for _ in range(MAX_TAG_DEPTH):
        if kind == "commit":
            break
        require(sha not in seen, "annotated tag cycle")
        seen.add(sha)
        metadata = api.get("/git/tags/" + sha)
        require(metadata.get("sha") == sha, "annotated tag object provenance mismatch")
        kind, sha = git_object(metadata.get("object"))
        chain.append((kind, sha))
    require(kind == "commit", "annotated tag depth exceeds limit")
    return sha, tuple(chain)


def valid_tag(tag: object) -> bool:
    if not isinstance(tag, str):
        return False
    try:
        size = len(tag.encode("utf-8", errors="strict"))
    except UnicodeError:
        return False
    return size <= MAX_TAG_LENGTH and TAG_PATTERN.fullmatch(tag) is not None


def target_branch(value: str) -> str:
    branch = value or FIXED_DEFAULT_BRANCH
    require(isinstance(branch, str), "invalid target branch")
    try:
        size = len(branch.encode("utf-8", errors="strict"))
    except UnicodeError:
        raise GateError("invalid target branch") from None
    require(size <= 200, "invalid target branch")
    require(not any(ord(c) <= 32 or ord(c) == 127 or c in "~^:?*[\\\\" for c in branch)
            and not any(c in branch for c in "]") and not any(s in branch for s in ("..", "@{"))
            and branch != "@" and not branch.endswith("."), "invalid target branch")
    require(all(part and not part.startswith((".", "-")) and not part.endswith(".lock")
                for part in branch.split("/")), "invalid target branch")
    return branch


def branch_head(api: GitHubAPI, branch: str) -> str:
    ref = api.get("/git/ref/heads/" + urllib.parse.quote(branch, safe=""))
    require(ref.get("ref") == "refs/heads/" + branch, "target branch ref mismatch")
    kind, sha = git_object(ref.get("object"))
    require(kind == "commit", "target branch must refer to a commit")
    return sha


class LocalGitGraph:
    """Fixed read-only Git commands in trusted checkout; no fetch or source exec.

    actions/checkout must checkout github.sha with fetch-depth: 0 (all branches
    and tags). Missing API snapshot objects fail closed, never trigger a fetch.
    """
    def _run(self, args: tuple[str, ...]) -> str:
        # No caller-selected executable/config/environment. In particular forbid
        # replacement objects, inherited GIT_DIR, fsmonitor and promisor fetching.
        env = {key: value for key, value in os.environ.items()
               if key in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR", "TMP", "TEMP")}
        env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
                    "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
        try:
            result = subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull, *args],
                stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=30,
                check=False, shell=False)
            require(result.returncode == 0, "trusted local Git graph unavailable or inconsistent")
            require(len(result.stdout) <= MAX_GIT_BYTES, "local Git metadata exceeds limit")
            return result.stdout.decode("utf-8", errors="strict").strip()
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise GateError("trusted local Git metadata read failed") from None

    def distances(self, head: str, workflow_sha: str) -> dict[str, int]:
        exact_sha(head, "target HEAD")
        exact_sha(workflow_sha, "workflow SHA")
        require(self._run(("rev-parse", "--is-shallow-repository")) == "false",
                "trusted checkout must contain complete history (fetch-depth: 0)")
        require(self._run(("rev-parse", "--verify", "--end-of-options", "HEAD")) == workflow_sha,
                "local checkout is not the trusted workflow SHA")
        self._run(("cat-file", "-e", head + "^{commit}"))
        text = self._run(("rev-list", "--parents", f"--max-count={MAX_COMMITS + 1}", head, "--"))
        parents = {}
        for line in text.splitlines():
            fields = line.split(" ")
            require(bool(fields), "invalid local commit graph")
            sha = exact_sha(fields[0], "local commit")
            require(sha not in parents, "duplicate local commit graph entry")
            parents[sha] = tuple(exact_sha(parent, "local parent") for parent in fields[1:])
            require(len(parents) <= MAX_COMMITS, "commit walk exceeds limit")
        require(head in parents and all(parent in parents for values in parents.values() for parent in values),
                "incomplete local commit graph")
        distances = {head: 0}
        pending = deque([head])
        while pending:
            sha = pending.popleft()
            for parent in parents[sha]:
                if parent not in distances:
                    distances[parent] = distances[sha] + 1
                    pending.append(parent)
        require(len(distances) == len(parents), "disconnected local commit graph")
        return distances

    def bind_tag(self, tag: str, sha: str, chain: tuple[tuple[str, str], ...]) -> None:
        require(valid_tag(tag), "invalid local tag")
        exact_sha(sha, "tag commit")
        ref = "refs/tags/" + tag
        raw = self._run(("rev-parse", "--verify", "--end-of-options", ref))
        peeled = self._run(("rev-parse", "--verify", "--end-of-options", ref + "^{commit}"))
        require(raw == chain[0][1] and peeled == sha, "API/local tag object or peeled commit mismatch")


def discover_tags(api: GitHubAPI) -> list[str]:
    tags = []
    seen = set()
    total = 0
    for page in range(1, MAX_TAGS // TAG_PAGE_SIZE + 2):
        entries = api.get("/tags", tag_page=page)
        require(isinstance(entries, list) and len(entries) <= TAG_PAGE_SIZE, "invalid tag page")
        total += len(entries)
        require(total <= MAX_TAGS, "tag enumeration exceeds limit")
        for item in entries:
            require(isinstance(item, dict) and isinstance(item.get("name"), str), "invalid tag metadata")
            tag = item["name"]
            require(tag not in seen, "duplicate tag during pagination")
            seen.add(tag)
            if valid_tag(tag):
                tags.append(tag)
        if len(entries) < TAG_PAGE_SIZE:
            return tags
    raise GateError("tag enumeration exceeds limit")


def verify_release(env: Mapping[str, str], mode: str = "resolve", api=None, graph=None) -> dict[str, str]:
    require(mode in ("resolve", "recheck"), "invalid gate mode")
    require(env.get("EVENT_NAME") == "workflow_dispatch", "only workflow_dispatch is trusted")
    require(env.get("WORKFLOW_REF") == "refs/heads/" + FIXED_DEFAULT_BRANCH,
            "workflow ref must be the fixed default branch, not a tag or PR")
    workflow_sha = exact_sha(env.get("WORKFLOW_SHA", env.get("GITHUB_SHA")), "workflow SHA")
    expected_value = env.get("EXPECTED_SHA")
    expected = exact_sha(expected_value, "expected SHA") if mode == "recheck" or expected_value is not None else None
    repository = env.get("REPOSITORY", "")
    require(REPO_PATTERN.fullmatch(repository) is not None, "invalid repository")
    tag = env.get("REQUESTED_TAG", "")
    require((mode == "resolve" and tag == "") or valid_tag(tag),
            "an existing v-prefixed SemVer release tag is required")
    branch = target_branch(env.get("TARGET_BRANCH", "")) if mode == "resolve" else None
    target = TARGETS.get(env.get("REQUESTED_TARGET", ""))
    require(target is not None, "target must be none, PYPI or testPYPI")
    require(env.get("GITHUB_API_URL", API_ROOT) == API_ROOT, "only the fixed GitHub API origin is supported")
    if api is None:
        api = GitHubAPI(repository, env.get("GH_TOKEN", ""))
    trusted_context(api, repository, workflow_sha)
    head = None
    if mode == "resolve":
        head = branch_head(api, branch)
        graph = LocalGitGraph() if graph is None else graph
        distances = graph.distances(head, workflow_sha)
        candidates = [tag] if tag else discover_tags(api)
        matches = []
        snapshots = {}
        for candidate in candidates:
            candidate_sha, candidate_chain = resolve_tag(api, candidate)
            snapshots[candidate] = (candidate_sha, candidate_chain)
            if candidate_sha in distances:
                graph.bind_tag(candidate, candidate_sha, candidate_chain)
                matches.append((distances[candidate_sha], candidate, candidate_sha, candidate_chain))
        require(bool(matches), "no legal release tag is an ancestor of the target branch HEAD")
        nearest = min(match[0] for match in matches)
        winners = [match for match in matches if match[0] == nearest]
        require(len(winners) == 1, "ambiguous release tags at the nearest parent-edge distance")
        _, tag, sha, chain = winners[0]
    else:
        sha, chain = resolve_tag(api, tag)
    if expected is not None:
        require(sha == expected, "release tag does not match the expected SHA (missing, wrong or moved tag)")
    # Detect movement during resolution even if an annotated tag is replaced by a
    # different object that happens to point at the same commit.
    second_sha, second_chain = resolve_tag(api, tag)
    require((second_sha, second_chain) == (sha, chain), "release tag moved during verification")
    if mode == "resolve":
        for candidate, snapshot in snapshots.items():
            if candidate != tag:
                require(resolve_tag(api, candidate) == snapshot, "release tag moved during verification")
        if env.get("REQUESTED_TAG", "") == "":
            require(discover_tags(api) == candidates, "tag listing moved during resolution")
        require(branch_head(api, branch) == head, "target branch HEAD moved during resolution")
    trusted_context(api, repository, workflow_sha)
    outputs = {"sha": sha, "tag": tag, "target": target}
    if mode == "resolve":
        outputs.update({"branch": branch, "head": head})
    return outputs


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("resolve", "recheck"), required=True)
    args = parser.parse_args(argv)
    try:
        outputs = verify_release(os.environ, args.mode)
        output_path = os.environ.get("GITHUB_OUTPUT")
        require(bool(output_path), "GITHUB_OUTPUT is required")
        # Values are validated before writing; no multiline delimiter or shell
        # interpolation is needed. Write only after every check has succeeded.
        with Path(output_path).open("a", encoding="utf-8", newline="\n") as output:
            output.write("".join(key + "=" + value + "\n" for key, value in outputs.items()))
        print("Release tag verified; target=" + outputs["target"])
        return 0
    except GateError as exc:
        print("Release gate denied: " + str(exc), file=sys.stderr)
        return 1
    except OSError:
        print("Release gate denied: output write failed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
