"""Partial live evidence must never become a verified complete green result."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('integration_summary', ROOT / 'scripts/summarize-integration.py')
summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summary)


def report(tmp_path, **updates):
    nodes = [f'test{i}' for i in range(10)]
    value = {'status': 'PASS', 'scope': 'LOCAL_E2E', 'passed': nodes, 'collection_only': False,
             'phases': [{'status': 'PASS', 'collected': nodes, 'passed': nodes, 'owned_cleanup': 'PASS', 'failures': []}]}
    value.update(updates)
    path = tmp_path / 'report.json'
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


def test_local_complete_is_not_full_project(tmp_path):
    value = summary.summarize(report(tmp_path))
    assert value['verified_complete'] and value['expected'] == 10
    assert value['scope'] != 'FULL_EDITOR_E2E'


def test_full_429_is_partial_not_green(tmp_path):
    path = report(tmp_path, status='INFRA_FAILURE', scope='FULL_EDITOR_E2E',
                  passed=[f'test{i}' for i in range(24)], phases=[{'owned_cleanup': 'PASS',
                  'passed': [f'test{i}' for i in range(24)], 'failures': [{'nodeid': 'rate_limit'}]}])
    value = summary.summarize(path)
    assert (value['passed'], value['failed'], value['not_run_or_unconfirmed']) == (24, 1, 4)
    assert not value['verified_complete']
    assert summary.main(['--report', str(path), '--markdown', str(tmp_path / 'summary.md')]) == 1


@pytest.mark.parametrize('updates', [
    {'passed': []}, {'passed': ['duplicate'] * 9}, {'collection_only': True},
    {'phases': [{'owned_cleanup': 'UNCONFIRMED', 'failures': []}]},
    {'scope': 'arbitrary'}, {'phases': []},
])
def test_incomplete_claim_fails_closed(tmp_path, updates):
    with pytest.raises(ValueError):
        summary.summarize(report(tmp_path, **updates))


# Read only plan metadata: importing the gate does not import application source,
# start a service, or perform requests. The summary itself remains data-only.
plan_spec = importlib.util.spec_from_file_location('summary_plan_fixture', ROOT / 'scripts/test-required-integration.py')
plan_fixture = importlib.util.module_from_spec(plan_spec)
plan_spec.loader.exec_module(plan_fixture)


def warn_value(scope='full', http_status=429):
    groups, _ = plan_fixture.plan(scope)
    expected = [node for _, selected in groups for node in selected]
    phases = []
    passed = []
    warning = None
    for _, selected in groups:
        blocked = next((node for node in selected if summary.public_node(node,
                        'FULL_EDITOR_E2E' if scope == 'full' else scope.upper())), None)
        if blocked is not None:
            warning = {'nodeid': blocked, 'phase': 'call', 'http_status': http_status,
                       'reason': 'PUBLIC_RATE_LIMIT_429' if http_status == 429 else 'PUBLIC_SERVICE_UNAVAILABLE'}
            phases.append({'status': 'WARN', 'collected': selected, 'expected_nodes': selected,
                           'passed': [], 'unverified': [blocked], 'not_run': [n for n in selected if n != blocked],
                           'public_warnings': [warning], 'owned_cleanup': 'PASS', 'failures': [],
                           'collection_only': False})
            break
        passed.extend(selected)
        phases.append({'status': 'PASS', 'collected': selected, 'expected_nodes': selected,
                       'passed': selected, 'unverified': [], 'not_run': [], 'public_warnings': [],
                       'owned_cleanup': 'PASS', 'failures': [], 'collection_only': False})
    assert warning is not None
    return {'status': 'WARN', 'scope': 'FULL_EDITOR_E2E' if scope == 'full' else scope.upper(),
            'expected_nodes': expected, 'passed': passed, 'unverified': [warning['nodeid']],
            'not_run': [n for n in expected if n not in passed and n != warning['nodeid']],
            'public_warnings': [warning], 'phases': phases, 'collection_only': False,
            'private_directory_cleanup': 'PASS', 'verified_complete': False}


def write_value(tmp_path, value):
    path = tmp_path / 'warning-report.json'
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


@pytest.mark.parametrize('status', [429, 502, 503, 504])
@pytest.mark.parametrize('scope', ['full', 'editor-core', 'editor-safety', 'editor-security'])
def test_typed_public_availability_warn_is_unverified_not_failed_or_passed(tmp_path, status, scope):
    raw = warn_value(scope, status)
    result = summary.summarize(write_value(tmp_path, raw))
    assert result['status'] == 'WARN' and not result['verified_complete']
    assert result['warning_count'] == result['unverified'] == 1
    assert result['failed'] == 0 and result['passed'] == len(raw['passed'])
    assert result['not_run'] == result['expected'] - result['passed'] - 1
    assert result['not_run_or_unconfirmed'] == result['not_run'] + result['unverified']
    if scope == 'full':
        assert len(raw['phases'][-1]['collected']) < len(raw['expected_nodes'])


@pytest.mark.parametrize('strict,expected', [(False, 0), (True, 1)])
def test_warn_cli_default_is_zero_but_formal_release_requires_complete(tmp_path, strict, expected, capsys):
    path = write_value(tmp_path, warn_value())
    markdown, gh = tmp_path / 'summary.md', tmp_path / 'gh.md'
    argv = ['--report', str(path), '--markdown', str(markdown), '--github-step-summary', str(gh)]
    assert summary.main(argv + (['--require-complete'] if strict else [])) == expected
    text = markdown.read_text()
    assert '| warnings | unverified | not run |' in text
    assert '| FULL_EDITOR_E2E | WARN | 29 | 10 | 0 | 1 | 1 | 18 | False |' in text
    assert 'warnings/unverified calls are not passed' in text
    assert 'cannot authorize formal release' in text
    assert 'test_official' not in text and gh.read_text() == '\n' + text
    assert json.loads(capsys.readouterr().out)['verified_complete'] is False


@pytest.mark.parametrize('scope,count', [('LOCAL_E2E', 10), ('FULL_EDITOR_E2E', 29)])
def test_exact_complete_pass_preserved_but_formal_requires_full_scope(tmp_path, scope, count):
    actual = [f'test{i}' for i in range(count)]
    path = report(tmp_path, scope=scope, passed=actual, expected_nodes=actual,
                  private_directory_cleanup='PASS', public_warnings=[], unverified=[], not_run=[],
                  phases=[{'status': 'PASS', 'collected': actual, 'passed': actual,
                           'owned_cleanup': 'PASS', 'failures': [], 'collection_only': False}])
    value = summary.summarize(path)
    assert value['verified_complete'] and value['passed'] == count
    assert value['failed'] == value['warning_count'] == value['unverified'] == value['not_run'] == 0
    for suffix in ([], ['--require-complete']):
        expected_exit = 1 if suffix and scope == 'LOCAL_E2E' else 0
        assert summary.main(['--report', str(path), '--markdown', str(tmp_path / 'summary.md')] + suffix) == expected_exit


def mutate_warn(value, attack):
    phase, warning = value['phases'][-1], value['public_warnings'][0]
    if attack in {'owned-cleanup', 'private-cleanup'}:
        (phase if attack == 'owned-cleanup' else value)[
            'owned_cleanup' if attack == 'owned-cleanup' else 'private_directory_cleanup'] = 'UNCONFIRMED'
    elif attack == 'earlier-cleanup':
        value['phases'][0]['owned_cleanup'] = 'UNCONFIRMED'
    elif attack in {'unknown-writes', 'uncertain-writes', 'hard-error', 'cleanup-error', 'permission'}:
        key, raw = {'unknown-writes': ('unknown_writes', ['unknown']), 'uncertain-writes': ('uncertainWrites', True),
                    'hard-error': ('error_type', 'AssertionError'), 'cleanup-error': ('cleanup_errors', ['PermissionError']),
                    'permission': ('failures', [{'nodeid': value['not_run'][0], 'phase': 'call', 'reason': 'AUTHENTICATION_401'}])}[attack]
        phase[key] = raw
    elif attack == 'missing-warnings':
        del value['public_warnings']
    elif attack == 'missing-phase-warning':
        del phase['public_warnings']
    elif attack == 'missing-unverified':
        del value['unverified']
    elif attack == 'missing-phase-not-run':
        del phase['not_run']
    elif attack == 'missing-expected':
        del value['expected_nodes']
    elif attack == 'status-mismatch':
        value['status'] = 'PASS'
    elif attack == 'phase-status':
        phase['status'] = 'PASS'
    elif attack == 'hard-phase-status':
        phase['status'] = 'INFRA_FAILURE'
    elif attack == 'complete':
        value['verified_complete'] = True
    elif attack == 'collection':
        phase['collection_only'] = True
    elif attack == 'reason-status':
        warning['reason'] = 'PUBLIC_SERVICE_UNAVAILABLE'
    elif attack == 'wrong-code':
        warning['http_status'] = 401
    elif attack == 'string-code':
        warning['http_status'] = '429'
    elif attack == 'bool-code':
        warning['http_status'] = True
    elif attack == 'wrong-warning-phase':
        warning['phase'] = 'setup'
    elif attack == 'extra-warning-key':
        warning['body'] = 'never output this'
    elif attack == 'phase-warning-drift':
        phase['public_warnings'] = [dict(warning, http_status=503, reason='PUBLIC_SERVICE_UNAVAILABLE')]
    elif attack == 'warning-duplicate':
        value['public_warnings'].append(dict(warning))
    elif attack == 'passed-duplicate':
        value['passed'].append(value['passed'][0])
    elif attack == 'passed-warning-conflict':
        value['passed'].append(warning['nodeid']); phase['passed'].append(warning['nodeid'])
    elif attack == 'missing-not-run':
        value['not_run'].pop()
    elif attack == 'overlarge-scope':
        value['expected_nodes'].append('extra'); value['not_run'].append('extra')
    elif attack == 'cross-phase-collected':
        phase['collected'].append(value['passed'][0])
    elif attack == 'uncollected-warning':
        phase['collected'].remove(warning['nodeid'])
    elif attack == 'phase-expected-drift':
        phase['expected_nodes'] = [warning['nodeid']]
    elif attack in {'rest-warning', 'unknown-session', 'unknown-public-node', 'wrong-scope'}:
        old = warning['nodeid']
        new = {'rest-warning': plan_fixture.REST[0],
               'unknown-session': 'tests/test_editor_official_safety.py::test_official_safety_unknown_session',
               'unknown-public-node': 'tests/test_editor_official_safety.py::test_official_safety_unreviewed',
               'wrong-scope': next(iter(plan_fixture.SECURITY))}[attack]
        if attack == 'wrong-scope':
            value['scope'] = 'EDITOR-CORE'
        # Replace all ownership metadata coherently; selector policy still denies.
        for container, key in ((value, 'expected_nodes'), (value, 'unverified'), (phase, 'collected'),
                               (phase, 'expected_nodes'), (phase, 'unverified')):
            container[key] = [new if n == old else n for n in container[key]]
        warning['nodeid'] = new
    elif attack == 'local-warning':
        value['scope'] = 'LOCAL_E2E'
    else:
        raise AssertionError(attack)


@pytest.mark.parametrize('attack', [
    'owned-cleanup', 'private-cleanup', 'earlier-cleanup', 'unknown-writes', 'uncertain-writes',
    'hard-error', 'cleanup-error', 'permission', 'missing-warnings', 'missing-phase-warning',
    'missing-unverified', 'missing-phase-not-run', 'missing-expected', 'status-mismatch',
    'phase-status', 'hard-phase-status', 'complete', 'collection', 'reason-status', 'wrong-code',
    'string-code', 'bool-code', 'wrong-warning-phase', 'extra-warning-key', 'phase-warning-drift',
    'warning-duplicate', 'passed-duplicate', 'passed-warning-conflict', 'missing-not-run',
    'overlarge-scope', 'cross-phase-collected', 'uncollected-warning', 'phase-expected-drift',
    'rest-warning', 'unknown-session', 'unknown-public-node', 'wrong-scope', 'local-warning',
])
def test_adversarial_warning_report_never_suppresses_hard_failures(tmp_path, attack):
    value = warn_value()
    mutate_warn(value, attack)
    path = write_value(tmp_path, value)
    with pytest.raises((ValueError, TypeError, KeyError)):
        summary.summarize(path)
    assert summary.main(['--report', str(path), '--markdown', str(tmp_path / 'summary.md')]) == 1


def managed_warn_value():
    value = warn_value('editor-core')
    phase = value['phases'][0]
    node = summary.MANAGED_EDITOR
    previous = value['public_warnings'][0]['nodeid']
    phase['public_warnings'][0]['nodeid'] = node
    phase['unverified'] = value['unverified'] = [node]
    phase['passed'] = value['passed'] = [n for n in phase['collected'] if n != previous]
    # The final managed selector is its own phase. Earlier core calls passed.
    core = phase['collected']
    core_pass = dict(phase, status='PASS', public_warnings=[], unverified=[], not_run=[], passed=core)
    warning = value['public_warnings'][0]
    blocked = {'mode': 'editor', 'status': 'actualBlocked', 'blocked_stage': 'proposal_upload',
               'stage': 'behavior', 'error_type': 'PublicServiceBlocked', 'http_status': 429,
               'public_warning': {'reason': warning['reason'], 'http_status': 429},
               'finally_all_owned_resources_closed': 'PASS', 'retained_root_cleanup_pending': 0,
               'cleanup_errors': [], 'cycles': [{'stage': 'behavior', 'status': 'actualBlocked', 'cleanup': 'PASS',
                                                'stages': {'cleanup': 'PASS'},
                                                'diagnostic': {'failure_class': 'PublicServiceBlocked'}}]}
    value.update(passed=core, not_run=[], phases=[core_pass,
        dict(status='WARN', collection_only=False, owned_cleanup='PASS', failures=[],
             collected=[node], expected_nodes=[node], passed=[], unverified=[node], not_run=[],
             public_warnings=[warning], managed_results={node: blocked})])
    return value


@pytest.mark.parametrize('attack', [None, 'missing', 'status', 'error', 'mode', 'stage', 'pending',
                                   'pending-bool', 'cleanup', 'cycle-cleanup', 'cycle-status', 'diagnostic',
                                   'warning-drift', 'hard-managed-other', 'top-stage', 'cycle-stage', 'passed-status'])
def test_managed_warn_requires_exact_public_blocked_proof_and_all_cleanup(tmp_path, attack):
    value = managed_warn_value()
    phase = value['phases'][-1]
    proof = phase['managed_results'][summary.MANAGED_EDITOR]
    if attack == 'missing':
        phase['managed_results'] = {}
    elif attack == 'hard-managed-other':
        first = value['phases'][0]
        first['managed_results'] = {first['passed'][0]: {'status': 'FAIL', 'error_type': 'PermissionError'}}
    elif attack is not None:
        key, raw = {'status': ('status', 'FAIL'), 'passed-status': ('status', 'PASS'),
                    'top-stage': ('stage', 'cleanup'), 'error': ('error_type', 'AssertionError'),
                    'mode': ('mode', 'lifecycle'), 'stage': ('blocked_stage', 'apply'),
                    'pending': ('retained_root_cleanup_pending', 1), 'pending-bool': ('retained_root_cleanup_pending', False),
                    'cleanup': ('finally_all_owned_resources_closed', 'UNCONFIRMED')} .get(attack, (None, None))
        if key:
            proof[key] = raw
        elif attack == 'cycle-cleanup':
            proof['cycles'][0]['stages']['cleanup'] = 'FAIL'
        elif attack == 'cycle-stage':
            proof['cycles'][0]['stage'] = 'cleanup'
        elif attack == 'cycle-status':
            proof['cycles'][0]['status'] = 'FAIL'
        elif attack == 'diagnostic':
            proof['cycles'][0]['diagnostic']['failure_class'] = 'PermissionError'
        elif attack == 'warning-drift':
            proof['public_warning']['http_status'] = 503
    path = write_value(tmp_path, value)
    if attack is None:
        result = summary.summarize(path)
        assert result['passed'] == 6 and result['unverified'] == 1 and result['not_run'] == 0
    else:
        with pytest.raises(ValueError):
            summary.summarize(path)
