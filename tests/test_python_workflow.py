"""Reusable Python grouping and complete gate, not hosted-runner evidence."""
from pathlib import Path
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_seven_python_combinations_grouped():
    root = yaml.safe_load((ROOT / '.github/workflows/test.yml').read_text())
    assert set(root['jobs']) == {'test', 'compatibility', 'integration', 'results'}
    assert root['jobs']['integration']['uses'] == './.github/workflows/integration.yml'
    assert root['jobs']['test']['uses'] == './.github/workflows/python-tests.yml'
    config = yaml.safe_load((ROOT / '.github/workflows/python-tests.yml').read_text())
    job = config['jobs']['test']
    combinations = {(r['python'], r['pydantic-major']) for r in job['strategy']['matrix']['include']}
    assert combinations == {('3.10', '1'), *((str('3.' + str(n)), '2') for n in range(10, 16))}
    assert len(job['strategy']['matrix']['include']) == len(combinations) == 7
    source = next(step for step in job['steps'] if step.get('id') == 'source_tests')
    assert source['run'] == 'python -m pytest tests/ -v --tb=short --junitxml=source-report.xml'
    assert 'if' not in source and not source.get('continue-on-error', False)
    assert 'matrix.' not in source['run']
    assert not any('pytest' in step.get('run', '') and ('--ignore' in step['run'] or '-k ' in step['run'])
                   for step in job['steps'])
    assert job['strategy']['fail-fast'] is False
    assert not job.get('continue-on-error', False)
    assert config['jobs']['results']['needs'] == ['test']
    assert config['jobs']['results']['steps'][0]['run'] == 'test "$MATRIX_RESULT" = success'


@pytest.mark.parametrize('job_id,required', [
    ('validate', {'verify'}),
    ('public-integration', {'verify', 'validate', 'build'}),
    ('build', {'verify'}),
    ('release', {'verify', 'validate', 'public-integration', 'build'}),
    ('publish', {'verify', 'validate', 'public-integration', 'build', 'release'}),
])
def test_publish_requires_current_run_validation_dependencies(job_id, required):
    config = yaml.safe_load((ROOT / '.github/workflows/publish.yml').read_text())
    triggers = config.get('on', config.get(True))
    assert set(triggers) == {'workflow_dispatch'}
    inputs = triggers['workflow_dispatch']['inputs']
    assert set(inputs) == {'target_branch', 'release_tag', 'publish_target'}
    assert inputs['target_branch']['type'] == 'string'
    assert inputs['target_branch']['required'] is False and inputs['target_branch']['default'] == 'master'
    assert inputs['release_tag']['type'] == 'string'
    assert inputs['release_tag']['required'] is False and inputs['release_tag']['default'] == ''
    assert inputs['publish_target']['default'] == 'none'
    job = config['jobs'][job_id]
    assert set(job['needs']) == required
    # Without always()/failure()/cancelled(), GitHub's implicit success() prevents
    # any failed, skipped or missing prerequisite from authorizing this job.
    assert all(token not in job.get('if', '') for token in ('always(', 'failure(', 'cancelled('))
    assert not job.get('continue-on-error', False)
    if job_id == 'validate':
        assert job['uses'] == './.github/workflows/test.yml'
        assert job['with'] == {'ref': '${{ needs.verify.outputs.sha }}'}
    elif job_id == 'public-integration':
        assert job['uses'] == './.github/workflows/integration.yml'
        assert job['with']['ref'] == '${{ needs.verify.outputs.sha }}'
        assert job['with']['scope'] == 'full'
        assert job['with']['require_complete'] is True
        assert job['with']['bridge_artifact_id'] == '${{ needs.build.outputs.bridge_artifact_id }}'


@pytest.mark.parametrize('python,major', [
    ('3.10', '1'), ('3.10', '2'), ('3.11', '2'), ('3.12', '2'),
    ('3.13', '2'), ('3.14', '2'), ('3.15', '2'),
])
def test_every_python_combination_runs_identical_complete_suite(python, major):
    job = yaml.safe_load((ROOT / '.github/workflows/python-tests.yml').read_text())['jobs']['test']
    assert job['strategy']['matrix']['include'].count({'python': python, 'pydantic-major': major}) == 1
    source = next(step for step in job['steps'] if step.get('id') == 'source_tests')
    assert source['run'] == 'python -m pytest tests/ -v --tb=short --junitxml=source-report.xml'
    assert 'if' not in source and not source.get('continue-on-error', False)
