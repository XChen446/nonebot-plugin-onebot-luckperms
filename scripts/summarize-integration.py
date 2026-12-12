"""Summarize exact live-suite evidence; WARN is unverified, never complete PASS."""
import argparse
import json
from pathlib import Path
import re

SCOPES = {'LOCAL_E2E': 10, 'FULL_EDITOR_E2E': 29,
          'EDITOR-CORE': 7, 'EDITOR-SAFETY': 11, 'EDITOR-SECURITY': 1}
STATUSES = {'PASS', 'WARN', 'FAIL', 'INFRA_FAILURE', 'COLLECTION_VERIFIED', 'NOT_RUN'}
WARNING_STATUSES = {'PUBLIC_RATE_LIMIT_429': {429},
                    'PUBLIC_SERVICE_UNAVAILABLE': {502, 503, 504}}
# Metadata-only reader: do not import/execute the gate, application or test source.
# These narrow selector families exclude REST, managed local modes, and the
# zero-upload unknown-session safety case. The producer owns the full plan.
PUBLIC_SELECTORS = {
    'core': (
        r'tests/test_editor_official_integration\.py::test_official_editor_manual_apply_and_replay',
        r'tests/test_editor_chat_integration\.py::test_chat_editor_apply_actual_backend\[(?:global|user|group)\]',
        r'tests/test_realtime_official_integration\.py::test_realtime_official_session_create',
        r'tests/test_realtime_safety\.py::test_real_single_session_typed_binding_and_withdrawal_zero_side_effects',
        r'tests/test_managed_official_integration\.py::test_real_managed_manual_editor_apply_readback_and_replay',
    ),
    'safety': (
        r'tests/test_editor_official_safety\.py::test_official_safety_(?:owner_and_proposal_code_binding|apply_permission_revoked_after_create|external_snapshot_conflict|parent_target_requires_direct_owner_membership)',
        r'tests/test_editor_official_safety\.py::test_official_safety_reserved_inheritance_change\[(?:add|remove)\]',
        r'tests/test_editor_official_safety\.py::test_official_safety_changed_unsupported_inheritance_first_stage\[(?:add|remove)-(?:temporary|false)\]',
    ),
    'security': (
        r'tests/test_editor_official_security\.py::test_enabled_argument_and_group_membership_preflight',
    ),
}


def nodes(value, label):
    if (not isinstance(value, list) or not all(isinstance(n, str) and n for n in value)
            or len(set(value)) != len(value)):
        raise ValueError('Invalid ' + label + ' node evidence')
    return set(value)


def public_node(node, scope):
    kinds = {'FULL_EDITOR_E2E': ('core', 'safety', 'security'),
             'EDITOR-CORE': ('core',), 'EDITOR-SAFETY': ('safety',),
             'EDITOR-SECURITY': ('security',)}.get(scope, ())
    return any(re.fullmatch(pattern, node) for kind in kinds for pattern in PUBLIC_SELECTORS[kind])


def warning_nodes(value, scope):
    if not isinstance(value, list):
        raise ValueError('Missing typed public warning evidence')
    selected = set()
    for warning in value:
        if not isinstance(warning, dict) or set(warning) != {'nodeid', 'phase', 'reason', 'http_status'}:
            raise ValueError('Invalid typed public warning fields')
        node, reason, status = warning['nodeid'], warning['reason'], warning['http_status']
        if (not isinstance(node, str) or not public_node(node, scope)
                or warning['phase'] != 'call' or not isinstance(reason, str)
                or type(status) is not int or status not in WARNING_STATUSES.get(reason, ())
                or node in selected):
            raise ValueError('Invalid typed public warning')
        selected.add(node)
    return selected


def unsafe_write_evidence(value):
    """An explicit unknown/uncertain write is never availability-only evidence."""
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = re.sub(r'[^a-z]', '', key.lower())
            if normalized in {'unknownwrite', 'unknownwrites', 'uncertainwrite', 'uncertainwrites'} and item:
                return True
            if unsafe_write_evidence(item):
                return True
    elif isinstance(value, list):
        return any(unsafe_write_evidence(item) for item in value)
    return False


MANAGED_EDITOR = 'tests/test_managed_official_integration.py::test_real_managed_manual_editor_apply_readback_and_replay'


def validate_managed(phase):
    results = phase.get('managed_results', {})
    if not isinstance(results, dict) or not set(results) <= set(phase['collected']):
        raise ValueError('Invalid managed evidence ownership')
    warnings = {w['nodeid']: w for w in phase['public_warnings']}
    if MANAGED_EDITOR in warnings and MANAGED_EDITOR not in results:
        raise ValueError('Missing managed public warning proof')
    for node, result in results.items():
        if not isinstance(result, dict):
            raise ValueError('Invalid managed evidence')
        if result.get('status') == 'PASS':
            if node in warnings or node not in phase['passed']:
                raise ValueError('Managed PASS conflicts with actual call evidence')
            if any(result.get(key) for key in ('error_type', 'reasons', 'cleanup_errors', 'public_warning')):
                raise ValueError('Managed PASS contains hard finding')
            continue
        warning = warnings.get(node)
        cycles = result.get('cycles')
        if (node != MANAGED_EDITOR or warning is None or result.get('mode') != 'editor'
                or result.get('status') != 'actualBlocked'
                or result.get('stage') != 'behavior' or result.get('blocked_stage') != 'proposal_upload'
                or result.get('error_type') != 'PublicServiceBlocked'
                or type(result.get('http_status')) is not int or result['http_status'] != warning['http_status']
                or result.get('public_warning') != {key: warning[key] for key in ('reason', 'http_status')}
                or result.get('finally_all_owned_resources_closed') != 'PASS'
                or type(result.get('retained_root_cleanup_pending')) is not int
                or result['retained_root_cleanup_pending'] != 0
                or result.get('cleanup_errors', []) != [] or result.get('reasons')
                or not isinstance(cycles, list) or len(cycles) != 1 or not isinstance(cycles[0], dict)
                or cycles[0].get('stage') != 'behavior'
                or cycles[0].get('status') != 'actualBlocked' or cycles[0].get('cleanup') != 'PASS'
                or not isinstance(cycles[0].get('stages'), dict)
                or cycles[0]['stages'].get('cleanup') != 'PASS'
                or not isinstance(cycles[0].get('diagnostic', {}), dict)
                or cycles[0].get('diagnostic', {}).get('failure_class', 'PublicServiceBlocked') != 'PublicServiceBlocked'):
            raise ValueError('Managed public warning lacks typed clean blocked proof')


def validate_warn(report, phases, passed, failures, expected):
    scope = report['scope']
    if (scope == 'LOCAL_E2E' or failures or report.get('collection_only') is not False
            or report.get('complete', False) is not False
            or report.get('verified_complete', False) is not False
            or report.get('private_directory_cleanup') != 'PASS'
            or unsafe_write_evidence(report)):
        raise ValueError('WARN lacks clean unverified public execution evidence')
    expected_nodes = nodes(report.get('expected_nodes'), 'expected')
    warnings = warning_nodes(report.get('public_warnings'), scope)
    unverified = nodes(report.get('unverified'), 'unverified')
    not_run = nodes(report.get('not_run'), 'not run')
    if (len(expected_nodes) != expected or not warnings or warnings != unverified
            or passed & unverified or passed & not_run or unverified & not_run
            or expected_nodes != passed | unverified | not_run):
        raise ValueError('Conflicting WARN aggregate evidence')
    collected_all, phase_warnings, phase_unverified = set(), [], set()
    for index, phase in enumerate(phases):
        if (phase.get('status') not in {'PASS', 'WARN'}
                or phase.get('owned_cleanup') != 'PASS'
                or phase.get('collection_only') is not False
                or any(phase.get(key) for key in ('failures', 'reasons', 'cleanup_errors',
                                                 'cleanup_error_type', 'error_type'))):
            raise ValueError('WARN includes hard phase failure or incomplete cleanup')
        collected = nodes(phase.get('collected'), 'collected')
        actual = nodes(phase.get('passed'), 'phase passed')
        blocked = nodes(phase.get('unverified'), 'phase unverified')
        untouched = nodes(phase.get('not_run'), 'phase not run')
        typed = warning_nodes(phase.get('public_warnings'), scope)
        if (not collected or collected_all & collected or not collected <= expected_nodes
                or actual & blocked or actual & untouched or blocked & untouched
                or collected != actual | blocked | untouched or blocked != typed
                or not untouched <= not_run):
            raise ValueError('Conflicting WARN phase evidence')
        if 'expected_nodes' in phase and nodes(phase['expected_nodes'], 'phase expected') != collected:
            raise ValueError('Phase collection differs from expected selectors')
        if phase['status'] == 'PASS' and (blocked or untouched or actual != collected):
            raise ValueError('PASS phase is incomplete')
        if phase['status'] == 'WARN' and (not typed or index != len(phases) - 1):
            raise ValueError('WARN must be a fail-stop public availability phase')
        validate_managed(phase)
        collected_all.update(collected)
        phase_unverified.update(blocked)
        phase_warnings.extend(phase['public_warnings'])
    if (warning_nodes(phase_warnings, scope) != warnings or phase_unverified != unverified
            or sorted(phase_warnings, key=lambda w: w['nodeid']) != sorted(report['public_warnings'], key=lambda w: w['nodeid'])
            or phases[-1]['status'] != 'WARN'
            or any(report.get(key) for key in ('failures', 'reasons', 'cleanup_errors',
                                              'cleanup_error_type', 'error_type'))):
        raise ValueError('WARN phases do not match aggregate evidence')
    return len(warnings), len(unverified), len(not_run)


def summarize(path):
    raw = Path(path).read_bytes()
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('Integration report too large')
    report = json.loads(raw)
    expected = SCOPES.get(report.get('scope'))
    if expected is None:
        raise ValueError('Unknown integration scope')
    status = report.get('status', 'NOT_RUN')
    if status not in STATUSES:
        raise ValueError('Unknown integration status')
    passed = nodes(report.get('passed'), 'passed')
    phases = report.get('phases')
    if not isinstance(phases, list) or not phases or not all(isinstance(p, dict) for p in phases):
        raise ValueError('Missing phase evidence')
    phase_passed = [node for phase in phases for node in phase.get('passed', [])]
    if nodes(phase_passed, 'phase passed') != passed:
        raise ValueError('Phase calls do not match aggregate evidence')
    failures = [failure for phase in phases for failure in phase.get('failures', [])]
    failed_nodes = {f['nodeid'] for f in failures}
    if passed & failed_nodes or len(passed) + len(failed_nodes) > expected:
        raise ValueError('Conflicting integration counts')
    complete = (status == 'PASS' and not report.get('collection_only')
                and len(passed) == expected and not failures
                and not report.get('public_warnings') and not report.get('unverified')
                and not report.get('not_run') and not unsafe_write_evidence(report)
                and report.get('private_directory_cleanup', 'PASS') == 'PASS'
                and not any(report.get(key) for key in ('failures', 'reasons', 'cleanup_errors', 'cleanup_error_type', 'error_type'))
                and all(p.get('status') == 'PASS' and p.get('owned_cleanup') == 'PASS'
                        and not p.get('collection_only') and not p.get('public_warnings')
                        and not p.get('unverified') and not p.get('not_run')
                        and not p.get('cleanup_errors') and not p.get('error_type')
                        and nodes(p.get('collected'), 'collected') == nodes(p.get('passed'), 'phase passed') for p in phases))
    if status == 'PASS' and not complete:
        raise ValueError('PASS lacks complete execution and cleanup')
    if 'expected_nodes' in report:
        expected_nodes = nodes(report['expected_nodes'], 'expected')
        if len(expected_nodes) != expected or not passed <= expected_nodes or (complete and passed != expected_nodes):
            raise ValueError('Scope count differs from expected selectors')
    warning_count, unverified_count = 0, 0
    not_run_count = expected - len(passed) - len(failed_nodes)
    if status == 'WARN':
        warning_count, unverified_count, not_run_count = validate_warn(report, phases, passed, failures, expected)
    result = {'status': status, 'scope': report['scope'],
              'expected': expected, 'passed': len(passed), 'failed': len(failed_nodes),
              'warning_count': warning_count, 'unverified': unverified_count, 'not_run': not_run_count,
              'not_run_or_unconfirmed': not_run_count + unverified_count,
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
    parser.add_argument('--require-complete', action='store_true',
                        help='Require FULL_EDITOR_E2E: all 29 actual calls and cleanup passed (formal releases)')
    args = parser.parse_args(argv)
    try:
        result = summarize(args.report)
        # Only controlled enums and numbers, never raw node IDs, secrets or bodies.
        text = ('## Required integration execution\n\n'
                '| scope | status | expected | passed | failed | warnings | unverified | not run | verified complete |\n'
                '| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n'
                f"| {result['scope']} | {result['status']} | {result['expected']} | {result['passed']} | {result['failed']} | {result['warning_count']} | {result['unverified']} | {result['not_run']} | {result['verified_complete']} |\n\n"
                'Counts are exact test-call evidence; warnings/unverified calls are not passed. '
                'WARN is not complete verification and cannot authorize formal release. '
                'Local completion does not prove full editor completion. '
                'Public-upload values are planned upper bounds, not JVM telemetry.\n')
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(text, encoding='utf-8')
        if args.github_step_summary:
            with args.github_step_summary.open('a', encoding='utf-8') as stream:
                stream.write('\n' + text)
        print(json.dumps(result))
        if args.require_complete:
            return 0 if result['verified_complete'] and result['scope'] == 'FULL_EDITOR_E2E' else 1
        return 0 if result['verified_complete'] or result['status'] == 'WARN' else 1
    except (OSError, ValueError, KeyError, TypeError):
        print('Integration summary: missing/invalid evidence; NOT VERIFIED')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
