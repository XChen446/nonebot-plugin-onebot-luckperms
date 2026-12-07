"""Exercise aggregation and release prerequisites without claiming remote CI."""
from pathlib import Path
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    return yaml.safe_load((ROOT / '.github/workflows' / name).read_text(encoding='utf-8'))


@pytest.mark.parametrize('source', ['success', 'failure', 'cancelled', 'skipped'])
@pytest.mark.parametrize('compatibility', ['success', 'failure', 'cancelled', 'skipped'])
@pytest.mark.parametrize('integration', ['success', 'failure', 'cancelled', 'skipped'])
def test_aggregate_accepts_only_all_success(source, compatibility, integration):
    config = workflow('test.yml')
    aggregate = config['jobs']['results']
    assert aggregate['needs'] == ['test', 'compatibility', 'integration']
    assert aggregate['if'] == '${{ always() }}'
    command = aggregate['steps'][0]['run']
    # Interpret the actual simple shell gate portably, not a source substring
    # asserting that some unrelated mention of success exists.
    lines = [line.strip() for line in command.splitlines() if line.strip()]
    assert lines == ['test "$MATRIX_RESULT" = success', 'test "$COMPATIBILITY_RESULT" = success', 'test "$INTEGRATION_RESULT" = success']
    values = {'$MATRIX_RESULT': source, '$COMPATIBILITY_RESULT': compatibility, '$INTEGRATION_RESULT': integration}
    accepted = all(values[line.split('"')[1]] == line.rsplit(' ', 1)[1] for line in lines)
    assert accepted is (source == compatibility == integration == 'success')


def test_supported_matrix_is_part_of_same_test_workflow():
    config = workflow('test.yml')
    assert config['jobs']['test']['uses'] == './.github/workflows/python-tests.yml'
    assert config['jobs']['test']['name'] == 'python-matrix'
    assert config['jobs']['compatibility']['uses'] == './.github/workflows/compatibility.yml'
    compat = workflow('compatibility.yml')['jobs']['compatibility']
    assert set(compat['strategy']['matrix']['lp']) == {'5.5.15', '5.5.93', 'latest'}
    assert set(compat['strategy']['matrix']['java']) == {'21', '25'}
    assert compat['strategy']['max-parallel'] == 2
    assert not compat.get('continue-on-error', False)
    assert compat['strategy']['fail-fast'] is False
    executions = [step for step in compat['steps'] if 'scripts/ci-compatibility.py --phase' in step.get('run', '')]
    assert [step['run'].split('--phase ', 1)[1].split()[0] for step in executions] == ['prepare', 'build', 'runtimefresh', 'finalize']
    assert all("--version '${{ matrix.lp }}'" in step['run'] for step in executions)
    assert all('latest-compatible' not in step['run'] for step in executions)
    assert all('runtimebundled' not in step['run'] for step in executions)
    aggregate = workflow('compatibility.yml')['jobs']['results']
    assert aggregate['if'] == '${{ always() }}'
    assert aggregate['needs'] == ['compatibility']
    assert aggregate['steps'][0]['run'] == 'test "$MATRIX_RESULT" = success'


def test_informational_candidate_and_pressure_do_not_authorize_release():
    for name in ('upstream-candidate.yml', 'stress.yml'):
        config = workflow(name)
        assert config['permissions'] == {'contents': 'read'}
        # PyYAML YAML1.1 interprets the GitHub key "on" as True.
        triggers = config.get('on', config.get(True))
        assert 'push' not in triggers and 'pull_request_target' not in triggers
    publish = workflow('publish.yml')
    # Assert the property that matters, not a literal label: publishing must run
    # on a GitHub-hosted runner, never a self-hosted one whose state an operator
    # controls. Which hosted image it picks is not this test's business.
    for job in publish['jobs'].values():
        runs_on = job.get('runs-on')
        if isinstance(runs_on, str):
            assert not runs_on.startswith('self-hosted'), runs_on
    assert 'compatibility_approved' not in '\n'.join(step.get('run', '') for step in publish['jobs']['verify']['steps'])
    triggers = publish.get('on', publish.get(True))
    assert set(triggers) == {'workflow_dispatch'}
    assert publish['jobs']['validate']['uses'] == './.github/workflows/test.yml'
    assert publish['jobs']['public-integration']['with']['scope'] == 'full'
    assert publish['jobs']['public-integration']['with']['require_complete'] is True
    assert publish['jobs']['build']['needs'] == ['verify']
