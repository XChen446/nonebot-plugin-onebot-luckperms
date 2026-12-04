#!/usr/bin/env python3
"""Read-only, fail-closed release-tag resolution for a trusted manual workflow.

Run this file from the workflow's trusted default-branch commit, never from tag
source in a privileged job. This gate does not authorize publishing by itself:
all required CI jobs must validate the returned SHA in this SAME workflow run.
Recheck the tag at build/publish boundaries; inspect source/wheel versions there.
No historical workflow run, job, artifact, checkout or release API is consulted.
"""
from __future__ import annotations

import argparse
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

    def get(self, path: str) -> dict:
        # Paths are generated locally. API object URLs and Link headers are never followed.
        require(path == "" or (path.startswith("/") and not any(c in path for c in "?#\\\r\n")),
                "invalid API path")
        url = self.base + path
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
                require(isinstance(value, dict), "API metadata must be an object")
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
    require(kind == "commit" and sha == workflow_sha,
            "workflow must execute the current trusted default-branch HEAD")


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


def verify_release(env: Mapping[str, str], mode: str = "resolve", api=None) -> dict[str, str]:
    require(mode in ("resolve", "recheck"), "invalid gate mode")
    require(env.get("EVENT_NAME") == "workflow_dispatch", "only workflow_dispatch is trusted")
    require(env.get("WORKFLOW_REF") == "refs/heads/" + FIXED_DEFAULT_BRANCH,
            "workflow ref must be the fixed default branch, not a tag or PR")
    workflow_sha = exact_sha(env.get("WORKFLOW_SHA", env.get("GITHUB_SHA")), "workflow SHA")
    expected = exact_sha(env.get("EXPECTED_SHA"), "expected SHA")
    repository = env.get("REPOSITORY", "")
    require(REPO_PATTERN.fullmatch(repository) is not None, "invalid repository")
    tag = env.get("REQUESTED_TAG", "")
    require(len(tag) <= MAX_TAG_LENGTH and TAG_PATTERN.fullmatch(tag) is not None,
            "an existing v-prefixed SemVer release tag is required")
    target = TARGETS.get(env.get("REQUESTED_TARGET", ""))
    require(target is not None, "target must be none, PYPI or testPYPI")
    require(env.get("GITHUB_API_URL", API_ROOT) == API_ROOT, "only the fixed GitHub API origin is supported")
    if api is None:
        api = GitHubAPI(repository, env.get("GH_TOKEN", ""))
    trusted_context(api, repository, workflow_sha)
    sha, chain = resolve_tag(api, tag)
    require(sha == expected, "release tag does not match the expected SHA (missing, wrong or moved tag)")
    # Detect movement during resolution even if an annotated tag is replaced by a
    # different object that happens to point at the same commit.
    second_sha, second_chain = resolve_tag(api, tag)
    require((second_sha, second_chain) == (sha, chain), "release tag moved during verification")
    trusted_context(api, repository, workflow_sha)
    return {"sha": sha, "tag": tag, "target": target}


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
