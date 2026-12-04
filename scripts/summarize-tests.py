"""Summarize an existing JUnit report; never run tests or infer execution from a file.

Pass the real runner outcome explicitly. Required integration consumers must also
use --require-no-skips; optional source-suite skips are visible, not a green upgrade.
Only bounded UTF-8 XML without DTD/entity declarations is accepted.
"""
from __future__ import annotations

import argparse
from collections import Counter
from importlib import metadata
import json
from pathlib import Path
import platform
import re
import sys
import xml.etree.ElementTree as ET

MAX_XML_BYTES = 16 * 1024 * 1024
MAX_TEXT = 2000
MAX_MARKDOWN_TEXT = 120
MAX_MARKDOWN_ROWS = 200
COUNTERS = {"tests": "collected", "failures": "failed", "errors": "error", "skipped": "skipped"}


def safe_text(value: object) -> str:
    """Render untrusted text as inert HTML entities, including Markdown delimiters."""
    text = str(value)[:MAX_MARKDOWN_TEXT]
    return "".join(
        c if c.isalnum() or c in " .,;:/=-" else f"&#{ord(c)};"
        for c in text
    )


def environment() -> dict:
    versions = {}
    for package in ("pytest", "pydantic", "nonebot2"):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = "not installed"
    return {"python": platform.python_version(), "implementation": platform.python_implementation(),
            "platform": platform.platform(), "packages": versions}


def parse_junit(path: Path) -> dict:
    # Read at most the bound + 1 even if the file changes after stat().
    with path.open("rb") as stream:
        raw = stream.read(MAX_XML_BYTES + 1)
    if len(raw) > MAX_XML_BYTES:
        raise ValueError("JUnit XML exceeds size limit")
    text = raw.decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise ValueError("JUnit XML DTD/entity declarations are forbidden")
    if "\x00" in text:
        raise ValueError("JUnit XML must use UTF-8")
    root = ET.fromstring(text)
    if root.tag not in {"testsuites", "testsuite"}:
        raise ValueError("Expected testsuites or testsuite root")

    cases = list(root.iter("testcase"))
    if not cases:
        raise ValueError("JUnit report has zero collected testcases; counters alone are not execution")
    outcomes = {}
    details = []
    skip_reasons: Counter = Counter()
    for case in cases:
        if any(child.tag == "testcase" for child in case.iter() if child is not case):
            raise ValueError("Nested testcase is invalid")
        found = [child for child in case if child.tag in {"failure", "error", "skipped"}]
        kinds = {child.tag for child in found}
        if len(kinds) > 1:
            raise ValueError("Testcase has conflicting outcomes")
        kind = next(iter(kinds), "passed")
        outcome = {"failure": "failed", "error": "error", "skipped": "skipped"}.get(kind, kind)
        outcomes[id(case)] = outcome
        name = case.get("classname", "") + "::" + case.get("name", "unnamed")
        reason = ""
        if found:
            reason = (found[0].get("message") or found[0].text or "No reason supplied")[:MAX_TEXT]
        if outcome == "skipped":
            skip_reasons[reason] += 1
        details.append({"name": name[:MAX_TEXT], "status": outcome, "reason": reason})

    # Each testcase contributes once; parent counters are checked, never added.
    for suite in root.iter():
        if suite.tag not in {"testsuites", "testsuite"}:
            continue
        descendants = list(suite.iter("testcase"))
        actual = Counter(outcomes[id(case)] for case in descendants)
        actual["collected"] = len(descendants)
        for attr, key in COUNTERS.items():
            if attr in suite.attrib:
                value = suite.attrib[attr]
                if not re.fullmatch(r"[0-9]+", value) or int(value) != actual[key]:
                    raise ValueError(f"JUnit suite counter mismatch: {attr}")
    counts = Counter(outcomes.values())
    return {"counts": {"collected": len(cases), **{key: counts[key] for key in
             ("passed", "failed", "error", "skipped")}},
            "skip_reasons": [{"reason": reason, "count": count}
                             for reason, count in sorted(skip_reasons.items())],
            "testcases": details}


def summarize(path: Path, *, role: str, test_outcome: str, require_no_skips: bool = False) -> dict:
    report = {"schema_version": 1, "role": role, "environment": environment(),
              "test_outcome": test_outcome, "require_no_skips": require_no_skips,
              "evidence_scope": "JUnit report only; not independent proof of execution or authorized E2E",
              "status": "summary_error", "verified_required": False,
              "counts": {key: 0 for key in ("collected", "passed", "failed", "error", "skipped")},
              "skip_reasons": [], "testcases": [], "summary_errors": []}
    try:
        report.update(parse_junit(path))
    except (OSError, ValueError, ET.ParseError) as exc:
        # Keep errors bounded; no raw XML or environment secrets enter stdout.
        report["summary_errors"].append(f"Invalid or missing JUnit report: {type(exc).__name__}")
        return report
    if test_outcome not in {"success", "failure"}:
        report["summary_errors"].append("No actual completed test run: runner outcome is " + test_outcome)
        return report
    counts = report["counts"]
    if test_outcome != "success" or counts["failed"] or counts["error"]:
        report["status"] = "failed"
    elif counts["skipped"] and require_no_skips:
        report["status"] = "failed"
        report["summary_errors"].append("Required integration must execute without skips")
    elif counts["skipped"]:
        report["status"] = "pass_with_skips"
    elif require_no_skips:
        report["status"] = "verified_required"
        report["verified_required"] = True
    else:
        report["status"] = "passed"
    return report


def markdown(report: dict) -> str:
    lines = ["## Python test execution summary", "",
             "- Status: " + safe_text(report["status"]),
             "- Role: " + safe_text(report["role"]),
             "- Runner outcome: " + safe_text(report["test_outcome"]),
             "- Required no-skips gate: " + str(report["require_no_skips"]),
             "- Verified required complete: " + str(report["verified_required"]),
             "- Evidence scope: " + safe_text(report["evidence_scope"]), "",
             "| collected | passed | failed | error | skipped |", "| --- | --- | --- | --- | --- |",
             "| " + " | ".join(str(report["counts"][key]) for key in
                 ("collected", "passed", "failed", "error", "skipped")) + " |", "",
             "### Execution environment", ""]
    env = report["environment"]
    for key in ("python", "implementation", "platform"):
        lines.append("- " + key + ": " + safe_text(env[key]))
    for key, value in env["packages"].items():
        lines.append("- " + key + ": " + safe_text(value))
    lines += ["", "### Skip reasons (grouped)", "", "| count | reason |", "| --- | --- |"]
    for item in report["skip_reasons"][:MAX_MARKDOWN_ROWS]:
        lines.append(f'| {item["count"]} | {safe_text(item["reason"])} |')
    if not report["skip_reasons"]:
        lines.append("| 0 | None recorded |")
    if len(report["skip_reasons"]) > MAX_MARKDOWN_ROWS:
        lines.append("\nAdditional reason groups are in the full JSON artifact.")
    lines += ["", "### Reported testcases (bounded preview)", "",
              "Failure/error/skip cases first; full testcase and reason data are in the JSON artifact.",
              "", "| testcase | status | reason |", "| --- | --- | --- |"]
    cases = sorted(report["testcases"], key=lambda item: item["status"] == "passed")
    for item in cases[:MAX_MARKDOWN_ROWS]:
        lines.append("| " + " | ".join(safe_text(item[key]) for key in ("name", "status", "reason")) + " |")
    omitted = max(0, len(cases) - MAX_MARKDOWN_ROWS)
    lines.append(f"\nPreview omitted {omitted} testcases; counts above remain exact.")
    for error in report["summary_errors"]:
        lines.append("\nSummary error: " + safe_text(error))
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--json", type=Path, required=True, dest="json_path")
    parser.add_argument("--markdown", type=Path, required=True)
    parser.add_argument("--github-step-summary", type=Path,
                        help="Explicit append destination; never implicitly read an environment path")
    parser.add_argument("--role", default="source suite excludes authorized E2E")
    parser.add_argument("--test-outcome", choices=("success", "failure", "skipped", "cancelled", "unknown"),
                        default="unknown", help="Actual runner outcome, not inferred from XML")
    parser.add_argument("--require-no-skips", action="store_true")
    args = parser.parse_args(argv)
    # Never overwrite the evidence or reuse an output as the append target.
    paths = [args.junit, args.json_path, args.markdown]
    if args.github_step_summary:
        paths.append(args.github_step_summary)
    if len({path.resolve() for path in paths}) != len(paths):
        parser.error("Input and output paths must be distinct")
    report = summarize(args.junit, role=args.role, test_outcome=args.test_outcome,
                       require_no_skips=args.require_no_skips)
    rendered = markdown(report)
    try:
        for path, content in ((args.json_path, json.dumps(report, indent=2, ensure_ascii=True) + "\n"),
                              (args.markdown, rendered)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        if args.github_step_summary:
            with args.github_step_summary.open("a", encoding="utf-8") as stream:
                stream.write("\n" + rendered)
    except OSError:
        print("Test summary: summary_error (cannot write evidence outputs)")
        return 1
    counts = report["counts"]
    print("Test summary: " + report["status"] + " " + " ".join(f"{key}={value}" for key, value in counts.items()))
    print("Runner outcome: " + report["test_outcome"] + "; required complete=" + str(report["verified_required"]))
    for error in report["summary_errors"]:
        print("Summary error: " + safe_text(error))
    return 0 if report["status"] in {"passed", "pass_with_skips", "verified_required"} else 1


if __name__ == "__main__":
    sys.exit(main())
