"""Reusable Python grouping and complete gate, not hosted-runner evidence."""
from pathlib import Path
import pytest
import yaml
from tests.test_release_gate import successful_jobs, verify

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
    assert job['strategy']['fail-fast'] is False
    assert not job.get('continue-on-error', False)
    assert config['jobs']['results']['needs'] == ['test']
    assert config['jobs']['results']['steps'][0]['run'] == 'test "$MATRIX_RESULT" = success'


@pytest.mark.parametrize('defect', ['missing315', 'flat', 'failed315', 'skipped315'])
def test_publish_requires_grouped315(monkeypatch, tmp_path, defect):
    jobs = successful_jobs()
    target = next(j for j in jobs if j['name'] == 'python-matrix / source-and-wheel-py3.15-pydantic2')
    if defect == 'missing315':
        jobs.remove(target)
    elif defect == 'flat':
        for job in jobs:
            job['name'] = job['name'].removeprefix('python-matrix / ')
    else:
        target['conclusion'] = 'failure' if defect == 'failed315' else 'skipped'
    with pytest.raises(AssertionError):
        verify(monkeypatch, tmp_path, jobs=jobs)
