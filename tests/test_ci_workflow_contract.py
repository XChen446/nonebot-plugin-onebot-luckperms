"""Validate workflow contracts, without claiming hosted runner execution."""
from pathlib import Path
import json
import re
import shlex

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
    assert len(steps) == 4 and sum('--phase build ' in s['run'] for s in steps) == 1
    assert len({s['run'].split('--cache ', 1)[1] for s in steps}) == 1
    assert [s['run'].split('--phase ')[1].split()[0] for s in steps] == ['prepare', 'build', 'runtimefresh', 'finalize']
    assert all('runtimebundled' not in s['run'] for s in steps)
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


REUSABLE_WORKFLOWS = ('python-tests.yml', 'compatibility.yml', 'integration.yml')
SCOPE_EXPRESSION = "${{ github.event_name == 'schedule' && 'full' || inputs.scope || 'local' }}"


def reusable_workflow(filename):
    return yaml.safe_load((ROOT / '.github/workflows' / filename).read_text(encoding='utf-8'))


@pytest.mark.parametrize('filename', REUSABLE_WORKFLOWS)
def test_reusable_workflow_has_explicit_immutable_ref_contract(filename):
    config = reusable_workflow(filename)
    triggers = config.get('on', config.get(True))
    assert triggers['workflow_call']['inputs']['ref'] == {
        'description': 'Exact verified commit SHA; empty uses the event SHA (PR merge commit)',
        'type': 'string', 'required': False, 'default': '',
    }
    assert config['permissions'] == {'contents': 'read'}
    checkouts = 0
    for job in config['jobs'].values():
        steps = job.get('steps', [])
        for index, step in enumerate(steps):
            if not step.get('uses', '').startswith('actions/checkout@'):
                continue
            if step['with'].get('path') == 'trusted-tools':
                assert filename == 'integration.yml'
                assert step['with'] == {'ref': '${{ github.sha }}', 'path': 'trusted-tools', 'persist-credentials': False}
                continue
            checkouts += 1
            assert step['with'] == {'ref': '${{ inputs.ref || github.sha }}', 'persist-credentials': False}
            confirm = steps[index + 1]
            assert confirm['name'] == 'Confirm immutable checkout'
            assert confirm['shell'] == 'python'
            assert confirm['env'] == {'VERIFIED_SHA': '${{ inputs.ref || github.sha }}'}
            assert 'if' not in confirm and not confirm.get('continue-on-error', False)
    assert checkouts == 1
    raw = (ROOT / '.github/workflows' / filename).read_text(encoding='utf-8')
    assert 'pull_request.head.sha' not in raw and 'github.head_ref' not in raw
    assert 'secrets.' not in raw and 'id-token:' not in raw


@pytest.mark.parametrize('filename', REUSABLE_WORKFLOWS)
@pytest.mark.parametrize('expected,head,accepted', [
    ('a' * 40, 'a' * 40, True),  # verified workflow_call SHA or event merge SHA
    ('b' * 40, 'a' * 40, False),
    ('main', 'a' * 40, False), ('v0.2.0', 'a' * 40, False),
    ('a' * 39, 'a' * 39, False), ('A' * 40, 'A' * 40, False),
    ('a' * 40 + '\n', 'a' * 40, False), ('', 'a' * 40, False),
])
def test_actual_checkout_verifier_refuses_mutable_or_mismatched_ref(monkeypatch, filename, expected, head, accepted):
    import subprocess
    config = reusable_workflow(filename)
    step = next(s for job in config['jobs'].values() for s in job.get('steps', [])
                if s.get('name') == 'Confirm immutable checkout')
    monkeypatch.setenv('VERIFIED_SHA', expected)
    calls = []
    def git(command, *, text):
        assert command == ['git', 'rev-parse', 'HEAD'] and text is True
        calls.append(command)
        return head + '\n'
    monkeypatch.setattr(subprocess, 'check_output', git)
    if accepted:
        exec(compile(step['run'], filename + '-checkout', 'exec'), {})
        assert len(calls) == 1
    else:
        with pytest.raises(AssertionError):
            exec(compile(step['run'], filename + '-checkout', 'exec'), {})
        if not re.fullmatch(r'[0-9a-f]{40}', expected):
            assert not calls


def scope_expression(expression, event, scope):
    # Evaluate only the reviewed GitHub boolean/string expression, never YAML code.
    assert expression.startswith('${{ ') and expression.endswith(' }}')
    body = expression[4:-3].replace('github.event_name', repr(event)).replace('inputs.scope', repr(scope))
    return eval(body.replace('&&', ' and ').replace('||', ' or '), {'__builtins__': {}}, {})


def test_integration_call_scope_and_distinct_artifact_contract():
    config = reusable_workflow('integration.yml')
    triggers = config.get('on', config.get(True))
    scope = triggers['workflow_call']['inputs']['scope']
    assert scope['type'] == 'string' and scope['default'] == 'local' and scope['required'] is False
    assert triggers['workflow_dispatch']['inputs']['scope']['options'] == [
        'local', 'editor-core', 'editor-safety', 'editor-security', 'full']
    assert triggers['schedule'] == [{'cron': '47 4 * * 1'}]
    assert config['concurrency'] == {'group': 'required-owned-integration', 'cancel-in-progress': False}
    job = config['jobs']['owned-local-integration']
    assert job['name'] == 'owned-' + SCOPE_EXPRESSION + '-integration'
    artifact = next(s for s in job['steps'] if 'upload-artifact@' in s.get('uses', ''))
    assert artifact['with']['name'] == 'required-owned-integration-${{ github.run_id }}-' + SCOPE_EXPRESSION
    assert artifact['if'] == 'always()' and artifact['with']['if-no-files-found'] == 'error'
    names = [artifact['with']['name'].replace('${{ github.run_id }}', '123').replace(
        SCOPE_EXPRESSION, scope_expression(SCOPE_EXPRESSION, 'workflow_dispatch', scope))
        for scope in ('local', 'full')]
    assert names == ['required-owned-integration-123-local', 'required-owned-integration-123-full']


@pytest.mark.parametrize('event', ['push', 'pull_request', 'workflow_dispatch', 'schedule'])
@pytest.mark.parametrize('scope', ['', 'local', 'editor-core', 'editor-safety', 'editor-security', 'full', 'invalid'])
def test_actual_integration_scope_fails_closed_before_runtime(monkeypatch, event, scope):
    steps = reusable_workflow('integration.yml')['jobs']['owned-local-integration']['steps']
    validate = next(s for s in steps if s.get('name') == 'Validate explicit integration scope')
    runtime = next(s for s in steps if s.get('name') == 'Real owned pinned-profile integration')
    assert steps.index(validate) < steps.index(runtime)
    assert 'if' not in validate and not validate.get('continue-on-error', False)
    assert validate['env']['SCOPE'] == runtime['env']['SCOPE'] == SCOPE_EXPRESSION
    effective = scope_expression(runtime['env']['SCOPE'], event, scope)
    allowed = scope_expression(runtime['env']['OBLP_REQUIRED_PUBLIC_ALLOW_WRITES'], event, scope)
    assert allowed == ('1' if event == 'schedule' or (event == 'workflow_dispatch' and scope != 'local') else '0')
    assert runtime['env']['OBLP_REQUIRED_LOCAL_ALLOW_WRITES'] == '1'
    assert completion_command(runtime, False) == ['python', 'scripts/test-required-integration.py', '--scope', '$SCOPE', '--public-budget', '48', '--report', 'required-integration-report.json', '--bridge-build', 'java-editor-bridge/target/release-assets/bridge-build.json']
    monkeypatch.setenv('SCOPE', effective)
    monkeypatch.setenv('EVENT_NAME', event)
    accepted = effective in ('local', 'editor-core', 'editor-safety', 'editor-security', 'full') and (
        effective == 'local' or event in ('workflow_dispatch', 'schedule'))
    if accepted:
        exec(compile(validate['run'], 'integration-scope', 'exec'), {})
    else:
        with pytest.raises(AssertionError):
            exec(compile(validate['run'], 'integration-scope', 'exec'), {})
    if event in ('push', 'pull_request'):
        assert allowed == '0'
    if event == 'schedule':
        assert effective == 'full' and allowed == '1'


@pytest.mark.parametrize('filename', ['publish.yml', 'integration.yml', 'compatibility.yml', 'stress.yml'])
def test_github_trigger_is_literal_on_not_yaml_boolean_serialization(filename):
    raw = (ROOT / '.github/workflows' / filename).read_text(encoding='utf-8')
    document = yaml.load(raw, Loader=yaml.BaseLoader)
    assert 'on' in document and 'true' not in document, 'GitHub requires literal on, not serialized YAML1.1 bool'
    assert isinstance(document['on'], dict)


def test_integration_receiver_uses_same_run_transport_and_data_only_verification():
    config = reusable_workflow('integration.yml')
    steps = config['jobs']['owned-local-integration']['steps']
    producer = next(s for s in steps if s.get('name') == 'Validate complete fixed bridge producer identity')
    download = next(s for s in steps if s.get('name') == 'Download only the same-run source-compiled release bridge artifact')
    verify = next(s for s in steps if s.get('name') == 'Verify downloaded bridge bytes with independent producer outputs')
    compile_local = next(s for s in steps if s.get('name') == 'Prepare official inputs and source-compile both local bridge profiles')
    runtime = next(s for s in steps if s.get('name') == 'Real owned pinned-profile integration')
    assert steps.index(producer) < steps.index(download) < steps.index(verify) < steps.index(runtime)
    assert download['with'] == {'artifact-ids': '${{ inputs.bridge_artifact_id }}', 'path': 'java-editor-bridge/target/release-assets', 'merge-multiple': True}
    assert download['if'] == verify['if'] == "inputs.bridge_artifact_id != ''"
    assert compile_local['if'] == "inputs.bridge_artifact_id == ''"
    assert verify['run'].startswith('python -I trusted-tools/scripts/verify-bridge-assets.py --mode recheck ')
    assert verify['env']['VERIFIED_SHA'] == '${{ inputs.ref || github.sha }}'
    assert ' --source-sha "$VERIFIED_SHA"' in compile_local['run']
    assert ' --bridge-build java-editor-bridge/target/release-assets/bridge-build.json' in runtime['run']
    assert not any(key in download['with'] for key in ('run-id', 'repository', 'github-token', 'name', 'pattern'))


@pytest.mark.parametrize('attack', [None, 'empty', 'partial', 'id', 'digest', 'manifest', 'jar', 'size', 'oversize'])
def test_integration_actual_producer_input_validation_is_all_or_none(monkeypatch, attack):
    config = reusable_workflow('integration.yml')
    step = next(s for s in config['jobs']['owned-local-integration']['steps'] if s.get('name') == 'Validate complete fixed bridge producer identity')
    values = {'BRIDGE_ARTIFACT_ID': '123', 'BRIDGE_ARTIFACT_DIGEST': 'a' * 64,
              'BRIDGE_MANIFEST_SHA': 'b' * 64, 'BRIDGE_5_5_15_SHA': 'c' * 64, 'BRIDGE_5_5_15_SIZE': '1234',
              'BRIDGE_5_5_93_SHA': 'd' * 64, 'BRIDGE_5_5_93_SIZE': '5678'}
    if attack == 'empty':
        values = dict.fromkeys(values, '')
    elif attack == 'partial':
        values['BRIDGE_MANIFEST_SHA'] = ''
    elif attack is not None:
        key, value = {'id': ('BRIDGE_ARTIFACT_ID', '1,2'), 'digest': ('BRIDGE_ARTIFACT_DIGEST', 'A' * 64),
                      'manifest': ('BRIDGE_MANIFEST_SHA', 'a' * 64 + '\n'), 'jar': ('BRIDGE_5_5_93_SHA', 'x' * 64),
                      'size': ('BRIDGE_5_5_15_SIZE', '-1'), 'oversize': ('BRIDGE_5_5_93_SIZE', str(8 * 1024 * 1024 + 1))}[attack]
        values[key] = value
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    if attack in (None, 'empty'):
        exec(compile(step['run'], 'integration-producer', 'exec'), {})
    else:
        with pytest.raises(AssertionError):
            exec(compile(step['run'], 'integration-producer', 'exec'), {})


def test_stress_latest_never_consumes_an_approved_profile_bridge_receipt():
    steps = reusable_workflow('stress.yml')['jobs']['stress']['steps']
    prepare = next(s for s in steps if s.get('name') == 'Prepare official inputs and source-compile owned bridge profiles')
    runtime = next(s for s in steps if s.get('name') == 'Owned isolated official REST and bridge health pressure')
    assert prepare['if'] == "matrix.lp != 'latest'"
    command = runtime['run']
    assert 'bridge_args=()' in command
    assert 'if [ "$VERSION" != latest ]; then' in command
    assert 'bridge_args=(--bridge-build java-editor-bridge/target/release-assets/bridge-build.json)' in command
    assert command.endswith('"${bridge_args[@]}"\n')
    assert 'candidate' not in runtime['env'] and 'ALLOW_LATEST' not in command


@pytest.mark.parametrize("filename,runtime_name", [
    ("compatibility.yml", "Real private runtime with source-built bridge (not a published Release)"),
    ("integration.yml", "Real owned pinned-profile integration"),
    ("stress.yml", "Owned isolated official REST and bridge health pressure"),
])
def test_github_download_token_is_runtime_step_only(filename, runtime_name):
    config = reusable_workflow(filename)
    assert config["permissions"] == {"contents": "read"}
    assert "GH_TOKEN" not in config.get("env", {})
    for job in config["jobs"].values():
        assert "GH_TOKEN" not in job.get("env", {})
        for step in job.get("steps", []):
            token = step.get("env", {}).get("GH_TOKEN")
            assert token == ("${{ github.token }}" if step.get("name") == runtime_name else None)


COMPLETE_EXPRESSION = "${{ inputs.require_complete && 'true' || 'false' }}"


def completion_command(step, require_complete):
    """Interpret only the actual reviewed bounded Bash array, never a substring."""
    assert step['shell'] == 'bash'
    assert step['env']['REQUIRE_COMPLETE'] == COMPLETE_EXPRESSION
    lines = step['run'].splitlines()
    assert lines[:4] == ['complete_args=()', 'if [ "$REQUIRE_COMPLETE" = true ]; then',
                         '  complete_args=(--require-complete)', 'fi']
    assert len(lines) == 5
    assert lines[-1].endswith(' "${complete_args[@]}"')
    assert '${{' not in step['run']
    command = shlex.split(lines[-1].removesuffix(' "${complete_args[@]}"'))
    return command + (['--require-complete'] if require_complete else [])


@pytest.mark.parametrize('required', [False, True])
def test_actual_integration_strict_flag_reaches_both_cli_entries(required):
    config = reusable_workflow('integration.yml')
    triggers = config.get('on', config.get(True))
    contract = triggers['workflow_call']['inputs']['require_complete']
    assert contract == {
        'description': 'Require complete PASS for formal releases; public availability WARN is otherwise unverified',
        'type': 'boolean', 'required': False, 'default': False,
    }
    job = config['jobs']['owned-local-integration']
    assert not job.get('continue-on-error', False)
    assert all(not step.get('continue-on-error', False) for step in job['steps'])
    runtime = next(s for s in job['steps'] if s.get('name') == 'Real owned pinned-profile integration')
    summary = next(s for s in job['steps'] if 'scripts/summarize-integration.py' in s.get('run', ''))
    assert 'if' not in runtime and summary['if'] == 'always()'
    base = ['python', 'scripts/test-required-integration.py', '--scope', '$SCOPE', '--public-budget', '48',
            '--report', 'required-integration-report.json', '--bridge-build', 'java-editor-bridge/target/release-assets/bridge-build.json']
    summary_base = ['python', 'scripts/summarize-integration.py', '--report', 'required-integration-report.json',
                    '--markdown', 'required-integration-summary.md', '--github-step-summary', '$GITHUB_STEP_SUMMARY']
    suffix = ['--require-complete'] if required else []
    assert completion_command(runtime, required) == base + suffix
    assert completion_command(summary, required) == summary_base + suffix
    # Ordinary callers inherit the false default; release cannot opt out.
    release = reusable_workflow('publish.yml')['jobs']['public-integration']
    assert release['with']['require_complete'] is True
    assert release['with']['scope'] == 'full'
