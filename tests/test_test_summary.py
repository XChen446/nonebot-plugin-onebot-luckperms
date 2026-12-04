"""Offline JUnit summary contracts; fixtures are not hosted/authorized E2E evidence."""
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("test_summary_script", ROOT / "scripts/summarize-tests.py")
summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summary)


def xml(tmp_path, body):
    path = tmp_path / "report.xml"
    path.write_text(body, encoding="utf-8")
    return path


def run(tmp_path, body, *extra, outcome="success"):
    path = xml(tmp_path, body)
    result = summary.main(["--junit", str(path), "--json", str(tmp_path / "report.json"),
                           "--markdown", str(tmp_path / "report.md"),
                           "--test-outcome", outcome, *extra])
    return result, json.loads((tmp_path / "report.json").read_text(encoding="utf-8")), (tmp_path / "report.md").read_text(encoding="utf-8")


def test_two_suites_and_parent_counters_not_double_counted(tmp_path, capsys):
    result, report, md = run(tmp_path, '''<testsuites tests="3" failures="0" errors="0" skipped="0">
      <testsuite tests="2"><testcase name="one"/><testcase name="two"/></testsuite>
      <testsuite tests="1"><testcase name="three"/></testsuite></testsuites>''')
    assert result == 0
    assert report["counts"] == {"collected": 3, "passed": 3, "failed": 0, "error": 0, "skipped": 0}
    assert report["status"] == "passed" and not report["verified_required"]
    assert "collected=3 passed=3 failed=0 error=0 skipped=0" in capsys.readouterr().out
    assert "source suite excludes authorized E2E" in md
    assert "python" in report["environment"] and "pydantic" in report["environment"]["packages"]
    assert all(name in md for name in ("one", "two", "three"))


def test_nested_suite_counts_once(tmp_path):
    path = xml(tmp_path, '<testsuites tests="1"><testsuite tests="1"><testsuite tests="1"><testcase/></testsuite></testsuite></testsuites>')
    assert summary.parse_junit(path)["counts"]["collected"] == 1


def test_errors_failures_and_skips_distinct(tmp_path):
    result, report, _ = run(tmp_path, '''<testsuite tests="4" failures="1" errors="1" skipped="1">
      <testcase/><testcase><failure message="assert"/></testcase>
      <testcase><error message="setup"/></testcase><testcase><skipped message="authorized only"/></testcase>
      </testsuite>''')
    assert result == 1 and report["status"] == "failed"
    assert report["counts"] == {"collected": 4, "passed": 1, "failed": 1, "error": 1, "skipped": 1}
    assert not report["verified_required"]


def test_optional_28_skips_visible_not_required_green(tmp_path):
    body = '<testsuite tests="29" skipped="28"><testcase/>' + '<testcase><skipped message="authorized E2E opt-in"/></testcase>' * 28 + '</testsuite>'
    result, report, md = run(tmp_path, body)
    assert result == 0 and report["status"] == "pass_with_skips"
    assert report["counts"]["skipped"] == 28 and not report["verified_required"]
    assert report["skip_reasons"] == [{"reason": "authorized E2E opt-in", "count": 28}]
    assert "| 28 | authorized E2E opt-in |" in md
    result, required, _ = run(tmp_path, body, "--require-no-skips")
    assert result == 1 and required["status"] == "failed" and not required["verified_required"]


def test_skip_reasons_grouped_with_text_fallback(tmp_path):
    _, report, _ = run(tmp_path, '<testsuite><testcase><skipped>offline</skipped></testcase><testcase><skipped message="offline"/></testcase><testcase><skipped/></testcase></testsuite>')
    assert report["skip_reasons"] == [{"reason": "No reason supplied", "count": 1}, {"reason": "offline", "count": 2}]


def test_required_complete_only_when_no_skips_or_failures(tmp_path):
    result, report, md = run(tmp_path, '<testsuite tests="1"><testcase/></testsuite>', "--require-no-skips", "--role", "required integration")
    assert result == 0 and report["status"] == "verified_required" and report["verified_required"]
    assert "JUnit report only" in md and "not independent proof" in md


@pytest.mark.parametrize("body", [
    '<testsuite>', '<junk/>', '<testsuite tests="0"/>',
    '<testsuite tests="3"/>',
    '<testsuite tests="2"><testcase/></testsuite>',
    '<testsuite tests="-1"><testcase/></testsuite>',
    '<testsuite errors="1"><testcase/></testsuite>',
    '<testsuites tests="2"><testsuite tests="1"><testcase/></testsuite></testsuites>',
    '<testsuite><testcase><failure/><skipped/></testcase></testsuite>',
    '<testsuite><testcase><testcase/></testcase></testsuite>',
    '<!DOCTYPE x [<!ENTITY x SYSTEM "file:///secret">]><testsuite><testcase name="&x;"/></testsuite>',
    '<!DOCTYPE testsuite><testsuite><testcase/></testsuite>',
])
def test_malformed_or_counter_only_is_summary_error(tmp_path, body):
    result, report, md = run(tmp_path, body)
    assert result == 1 and report["status"] == "summary_error"
    assert report["summary_errors"] and not report["verified_required"]
    assert "Summary error:" in md


def test_missing_report_still_writes_both_outputs(tmp_path):
    result = summary.main(["--junit", str(tmp_path / "missing.xml"), "--json", str(tmp_path / "report.json"),
                           "--markdown", str(tmp_path / "report.md"), "--test-outcome", "success"])
    assert result == 1
    assert json.loads((tmp_path / "report.json").read_text())["status"] == "summary_error"
    assert "Summary error" in (tmp_path / "report.md").read_text()


@pytest.mark.parametrize("outcome", ["unknown", "skipped", "cancelled"])
def test_report_without_actual_completed_run_not_success(tmp_path, outcome):
    result, report, _ = run(tmp_path, '<testsuite tests="1"><testcase/></testsuite>', outcome=outcome)
    assert result == 1 and report["status"] == "summary_error"
    assert "No actual completed test run" in report["summary_errors"][0]


def test_default_runner_outcome_does_not_infer_run_from_file(tmp_path):
    path = xml(tmp_path, '<testsuite><testcase/></testsuite>')
    assert summary.main(["--junit", str(path), "--json", str(tmp_path / "r.json"), "--markdown", str(tmp_path / "r.md")]) == 1
    assert json.loads((tmp_path / "r.json").read_text())["test_outcome"] == "unknown"


def test_failed_runner_never_upgraded_by_green_xml(tmp_path):
    result, report, _ = run(tmp_path, '<testsuite><testcase/></testsuite>', outcome="failure")
    assert result == 1 and report["status"] == "failed"


def test_xml_read_is_bounded_and_utf8_only(tmp_path, monkeypatch):
    monkeypatch.setattr(summary, "MAX_XML_BYTES", 50)
    result, report, _ = run(tmp_path, '<testsuite><testcase name="' + 'a' * 50 + '"/></testsuite>')
    assert result == 1 and report["status"] == "summary_error"
    path = tmp_path / "report.xml"
    path.write_bytes('<testsuite><testcase/></testsuite>'.encode("utf-16"))
    with pytest.raises(ValueError):
        summary.parse_junit(path)


def test_markdown_html_backticks_and_control_characters_inert(tmp_path):
    payload = '&lt;script&gt;alert(1)&lt;/script&gt;`[x](https://evil)![x](evil)|&#10;## forged'
    result, report, md = run(tmp_path, f'<testsuite><testcase name="{payload}"><skipped message="{payload}"/></testcase></testsuite>',
                             "--role", '<b>`role`|\n## forged')
    assert result == 0 and report["status"] == "pass_with_skips"
    for forbidden in ("<script>", "<b>", "`", "[x]", "![", "\n## forged", "https://evil)"):
        assert forbidden not in md
    assert "&#60;script&#62;" in md and "&#96;" in md and "&#124;" in md


def test_step_summary_explicit_append_not_implicit_environment(tmp_path, monkeypatch):
    implicit = tmp_path / "implicit"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(implicit))
    step = tmp_path / "step"
    step.write_text("prior summary\n", encoding="utf-8")
    result, _, md = run(tmp_path, '<testsuite><testcase/></testsuite>', "--github-step-summary", str(step))
    assert result == 0 and step.read_text(encoding="utf-8") == "prior summary\n\n" + md
    assert not implicit.exists()


def test_no_input_output_alias(tmp_path):
    path = xml(tmp_path, '<testsuite><testcase/></testsuite>')
    with pytest.raises(SystemExit):
        summary.main(["--junit", str(path), "--json", str(path), "--markdown", str(tmp_path / "r.md")])
    assert path.read_text() == '<testsuite><testcase/></testsuite>'


def test_markdown_preview_bounded_full_json_exact(tmp_path):
    body = '<testsuite>' + '<testcase name="passing"/>' * 250 + '<testcase name="last failure"><failure message="' + '&#96;' * 2000 + '"/></testcase></testsuite>'
    result, report, md = run(tmp_path, body)
    assert result == 1 and report["counts"]["collected"] == 251
    assert len(report["testcases"]) == 251
    assert "last failure" in md and "Preview omitted 51 testcases" in md
    assert len(md.encode("utf-8")) < 1000000
    assert md.count("| ::passing |") == 199


def test_source_workflow_preserves_full_selection_and_visible_summary():
    config = yaml.safe_load((ROOT / '.github/workflows/python-tests.yml').read_text(encoding="utf-8"))
    job = config["jobs"]["test"]
    assert job["name"] == 'source-and-wheel-py${{ matrix.python }}-pydantic${{ matrix.pydantic-major }}'
    assert len(job["strategy"]["matrix"]["include"]) == 7
    steps = job["steps"]
    source = next(s for s in steps if s.get("name") == "Full Python source suite")
    assert source["run"] == "python -m pytest tests/ -v --tb=short --junitxml=source-report.xml"
    assert source["id"] == "source_tests" and "continue-on-error" not in source
    visible = steps[steps.index(source) + 1]
    assert visible["if"] == "always()"
    assert "scripts/summarize-tests.py" in visible["run"]
    assert '--github-step-summary "$GITHUB_STEP_SUMMARY"' in visible["run"]
    assert visible["env"]["TEST_OUTCOME"] == '${{ steps.source_tests.outcome }}'
    assert '--test-outcome "$TEST_OUTCOME"' in visible["run"]
    assert "--require-no-skips" not in visible["run"]
    assert "source suite excludes authorized E2E" in visible["run"]
    upload = next(s for s in steps if "upload-artifact@" in s.get("uses", ""))
    assert set(upload["with"]["path"].split()) == {"source-report.xml", "source-summary.json", "source-summary.md"}
    assert upload["if"] == "always()"
