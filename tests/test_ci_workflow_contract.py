"""Validate workflow contracts, without claiming hosted runner execution."""
from pathlib import Path
import json
import re

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('filename', ['compatibility.yml', 'stress.yml', 'upstream-candidate.yml'])
def test_workflows_are_bounded_and_pinned(filename):
    raw = (ROOT / '.github/workflows' / filename).read_text(encoding='utf-8')
    document = yaml.safe_load(raw)
    assert document['permissions'] == {'contents': 'read'}
    for job in document['jobs'].values():
        if 'steps' not in job:
            continue
        if job.get('needs'):
            continue  # aggregation contains no owned workload
        assert 1 <= job['timeout-minutes'] <= 25
        for step in job['steps']:
            if 'uses' in step:
                reference = step['uses']
                digest = reference.rsplit('@', 1)[1]
                assert len(digest) == 40 and all(c in '0123456789abcdef' for c in digest)
            assert not step.get('continue-on-error', False)
    assert 'pull_request_target' not in raw and 'secrets.' not in raw


def test_compatibility_limits_total_jvm_matrix_parallelism():
    document = yaml.safe_load((ROOT / '.github/workflows/compatibility.yml').read_text())
    job = document['jobs']['compatibility']
    assert job['strategy']['max-parallel'] == 2
    assert job['strategy']['matrix']['lp'] == ['5.5.15', '5.5.93', 'latest']
    assert job['strategy']['matrix']['java'] == ['21', '25']
    assert len(job['strategy']['matrix']['lp']) * len(job['strategy']['matrix']['java']) == 6
    assert job['name'] == 'lp-${{ matrix.lp }}-java-${{ matrix.java }}'
    assert job['strategy']['fail-fast'] is False
    artifact = next(step for step in job['steps'] if 'upload-artifact@' in step.get('uses', ''))
    assert artifact['if'] == 'always()'
    assert artifact['with']['name'] == 'compatibility-lp-${{ matrix.lp }}-java-${{ matrix.java }}'
    assert artifact['with']['if-no-files-found'] == 'error'


def test_compatibility_visible_phases_are_real_nonrepeating_cli_steps():
    job = yaml.safe_load((ROOT / '.github/workflows/compatibility.yml').read_text())['jobs']['compatibility']
    steps = [s for s in job['steps'] if 'scripts/ci-compatibility.py --phase' in s.get('run', '')]
    assert steps[0]['name'] == 'Resolve and verify official artifacts'
    assert steps[1]['name'] == 'Compile exact profile and run six Java suites + ABI'
    assert len(steps) == 5 and sum('--phase build ' in s['run'] for s in steps) == 1
    assert len({s['run'].split('--cache ', 1)[1] for s in steps}) == 1
    assert steps[3]['if'] == "matrix.lp != 'latest'"
    assert all('continue-on-error' not in s for s in steps)


def test_stress_is_not_attached_to_public_editor_or_release():
    document = yaml.safe_load((ROOT / '.github/workflows/stress.yml').read_text())
    assert document['concurrency']['cancel-in-progress'] is False
    job = document['jobs']['stress']
    assert job['strategy']['max-parallel'] == 1
    step = next(s for s in job['steps'] if s.get('name') == 'Owned isolated official REST and bridge health pressure')
    assert step['env']['OBLP_STRESS_ALLOW_WRITES'] == '1'
    assert 'scripts/stress-managed.py' in step['run']
    assert 'test-managed.py' not in step['run']
    assert step['env']['VERSION'] == '${{ matrix.lp }}'
    assert job['name'] == 'stress-lp-${{ matrix.lp }}'
    assert job['strategy']['fail-fast'] is False
    tools = next(s for s in job['steps'] if s.get('name') == 'Verify candidate preparation and build tools')
    assert all(command in tools['run'] for command in ('command -v pwsh', 'docker info', 'javac -version'))
    java = next(s for s in job['steps'] if 'setup-java@' in s.get('uses', ''))
    assert java['with']['java-version'] == '21'
    artifact = next(s for s in job['steps'] if 'upload-artifact@' in s.get('uses', ''))
    assert '${{ matrix.lp }}' in artifact['with']['name']


@pytest.mark.parametrize('selection,expected', [
    ('', ['5.5.15', '5.5.93', 'latest']),
    ('all', ['5.5.15', '5.5.93', 'latest']),
    ('5.5.15', ['5.5.15']), ('5.5.93', ['5.5.93']), ('latest', ['latest']),
])
def test_stress_dispatch_and_schedule_actual_matrix(selection, expected):
    document = yaml.safe_load((ROOT / '.github/workflows/stress.yml').read_text())
    triggers = document.get('on', document.get(True))
    version = triggers['workflow_dispatch']['inputs']['version']
    assert version['type'] == 'choice'
    assert version['default'] == 'all'
    assert version['options'] == ['all', '5.5.15', '5.5.93', 'latest']
    assert triggers['schedule']
    expression = document['jobs']['stress']['strategy']['matrix']['lp']
    # Parse the actual bounded expression, then exercise its JSON branches.
    # Changes to operators, input or fallback must update this contract explicitly.
    match = re.fullmatch(
        r"\$\{\{ fromJSON\(\(inputs\.version == '' \|\| inputs\.version == 'all'\) && '([^']+)' \|\| format\('([^']+)', inputs\.version\)\) \}\}",
        expression,
    )
    assert match, expression
    actual = json.loads(match[1] if selection in ('', 'all') else match[2].replace('{0}', selection))
    assert actual == expected
    assert 'latest-compatible' not in expression


def test_no_unfixed_pip_upgrade_in_source_workflow():
    document = yaml.safe_load((ROOT / '.github/workflows/python-tests.yml').read_text())
    scripts = '\n'.join(step.get('run', '') for step in document['jobs']['test']['steps'])
    assert '--upgrade pip' not in scripts
    install = next(step for step in document['jobs']['test']['steps'] if step.get('name') == 'Install source-test dependencies')
    assert install['env']['CI_LOCK'] == 'requirements/ci-pydantic${{ matrix.pydantic-major }}.txt'
    assert 'python -m pip install --require-hashes --only-binary=:all: -r "$CI_LOCK"' in install['run']
    assert "python -m pip install --no-deps --no-build-isolation '.[test]'" in install['run']
    assert 'python scripts/test-installed.py --lock "$CI_LOCK"' in scripts


@pytest.mark.parametrize('filename', ['compatibility.yml', 'stress.yml', 'upstream-candidate.yml', 'publish.yml'])
def test_workflow_dependencies_use_hash_lock(filename):
    document = yaml.safe_load((ROOT / '.github/workflows' / filename).read_text())
    scripts = '\n'.join(step.get('run', '') for job in document['jobs'].values() for step in job.get('steps', []))
    installs = [line.strip() for line in scripts.splitlines() if 'python -m pip install' in line]
    lock = 'ci-probe.txt' if filename == 'upstream-candidate.yml' else 'ci-pydantic2.txt'
    assert f'python -m pip install --require-hashes --only-binary=:all: -r requirements/{lock}' in installs
    assert all(('--require-hashes' in line and '--only-binary=:all:' in line)
               or "--no-deps --no-build-isolation '.[test]'" in line for line in installs)
    assert '--upgrade pip' not in scripts
    if filename == 'publish.yml':
        assert 'python -m build --no-isolation' in scripts
        assert '"--lock","requirements/ci-pydantic2.txt"' in scripts
