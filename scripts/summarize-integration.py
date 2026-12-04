"""Summarize exact live-suite evidence; never turn partial execution into PASS."""
import argparse
import json
from pathlib import Path

SCOPES = {'LOCAL_E2E': 9, 'FULL_EDITOR_E2E': 28,
          'EDITOR-CORE': 7, 'EDITOR-SAFETY': 11, 'EDITOR-SECURITY': 1}


def summarize(path):
    raw = Path(path).read_bytes()
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('Integration report too large')
    report = json.loads(raw)
    expected = SCOPES.get(report.get('scope'))
    if expected is None:
        raise ValueError('Unknown integration scope')
    passed = report.get('passed')
    phases = report.get('phases')
    if not isinstance(passed, list) or not all(isinstance(n, str) for n in passed) or len(set(passed)) != len(passed):
        raise ValueError('Invalid passed node evidence')
    if not isinstance(phases, list):
        raise ValueError('Missing phase evidence')
    if not phases:
        raise ValueError('Missing phase evidence')
    phase_passed = [node for phase in phases for node in phase.get('passed', [])]
    if len(set(phase_passed)) != len(phase_passed) or set(phase_passed) != set(passed):
        raise ValueError('Phase calls do not match aggregate evidence')
    failures = [failure for phase in phases for failure in phase.get('failures', [])]
    failed_nodes = {f['nodeid'] for f in failures}
    if set(passed) & failed_nodes or len(passed) + len(failed_nodes) > expected:
        raise ValueError('Conflicting integration counts')
    complete = (report.get('status') == 'PASS' and not report.get('collection_only')
                and len(passed) == expected and not failures
                and all(p.get('status') == 'PASS' and p.get('owned_cleanup') == 'PASS'
                        and not p.get('collection_only')
                        and isinstance(p.get('collected'), list)
                        and len(p['collected']) == len(set(p['collected']))
                        and set(p['collected']) == set(p.get('passed', [])) for p in phases))
    if report.get('status') == 'PASS' and not complete:
        raise ValueError('PASS lacks complete execution and cleanup')
    result = {'status': report.get('status', 'NOT_RUN'), 'scope': report['scope'],
              'expected': expected, 'passed': len(passed), 'failed': len(failed_nodes),
              'not_run_or_unconfirmed': expected - len(passed) - len(failed_nodes),
              'verified_complete': complete,
              'public_upload_reservation': report.get('public_upload_upper_bound'),
              'public_budget': report.get('public_budget'),
              'cleanup': [p.get('owned_cleanup', 'UNCONFIRMED') for p in phases]}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--markdown', type=Path, required=True)
    parser.add_argument('--github-step-summary', type=Path)
    args = parser.parse_args(argv)
    try:
        result = summarize(args.report)
        # Only controlled enums and numbers, never raw node IDs, secrets or bodies.
        text = ('## Required integration execution\n\n'
                '| scope | status | expected | passed | failed | not run/unconfirmed | verified complete |\n'
                '| --- | --- | --- | --- | --- | --- | --- |\n'
                f"| {result['scope']} | {result['status'] if result['status'] in {'PASS','FAIL','INFRA_FAILURE','COLLECTION_VERIFIED','NOT_RUN'} else 'INVALID'} | {result['expected']} | {result['passed']} | {result['failed']} | {result['not_run_or_unconfirmed']} | {result['verified_complete']} |\n\n"
                'Counts are exact test-call evidence; local completion does not prove full editor completion. '
                'Public-upload values are planned upper bounds, not JVM telemetry.\n')
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(text, encoding='utf-8')
        if args.github_step_summary:
            with args.github_step_summary.open('a', encoding='utf-8') as stream:
                stream.write('\n' + text)
        print(json.dumps(result))
        return 0 if result['verified_complete'] else 1
    except (OSError, ValueError, KeyError, TypeError):
        print('Integration summary: missing/invalid evidence; NOT VERIFIED')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
