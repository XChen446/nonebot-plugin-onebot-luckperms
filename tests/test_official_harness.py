"""Local fixtures only: governance evidence, never official semantic evidence."""
from unittest.mock import AsyncMock
import pytest
from tests.official.harness import (
    configuration, EntityLedger, MissingOfficialEnvironment,
    UnsafeOfficialTarget, CleanupResidualError, PageSessionLease, PublicServiceBlocked,
)
from nonebot_plugin_onebot_luckperms.backend import BackendHTTPError, PermissionNode
from tests.official.builtin import builtin_preflight, ExactBootstrapClient


@pytest.fixture
def settings():
    return {'OBLP_INTEGRATION_URL': 'http://127.0.0.1:18080',
            'OBLP_INTEGRATION_API_KEY': 'fixture-secret',
            'OBLP_EDITOR_INTEGRATION_URL': 'http://localhost:18081',
            'OBLP_EDITOR_INTEGRATION_KEY': 'fixture-bridge-secret',
            'OBLP_INTEGRATION_ALLOW_WRITES': '1', 'SUITE': '1'}


@pytest.mark.parametrize('target', [
    'http://example.invalid:18080', 'http://127.0.0.1:8080',
    'https://localhost:18080', 'http://localhost:18081',
    'http://localhost.example.invalid:18080', 'http://127.0.0.2:18080',
    'http://localhost:18080?secret=hidden', 'http://localhost:18080/#hidden',
    'http://user:secret@localhost:18080', 'http://localhost:18080/api',
    'http://localhost:bad', 'http://[::1:18080', 'http://localhost:18080\\evil',
])
def test_refuses_unsafe_rest_before_authorization_or_clients(settings, target):
    settings['OBLP_INTEGRATION_URL'] = target
    settings.pop('OBLP_INTEGRATION_ALLOW_WRITES')
    with pytest.raises(UnsafeOfficialTarget) as error:
        configuration('SUITE', editor=True, env=settings)
    assert 'hidden' not in str(error.value) and 'secret' not in str(error.value)


@pytest.mark.parametrize('target', ['http://example.invalid:18081', 'http://localhost:18080',
                                    'https://localhost:18081', 'http://localhost:18081/path'])
def test_refuses_unsafe_bridge(settings, target):
    settings['OBLP_EDITOR_INTEGRATION_URL'] = target
    with pytest.raises(UnsafeOfficialTarget):
        configuration('SUITE', editor=True, env=settings)


@pytest.mark.parametrize('host', ['localhost', '127.0.0.1', '[::1]'])
def test_accepts_only_explicit_local_ports(settings, host):
    settings['OBLP_INTEGRATION_URL'] = f'http://{host}:18080'
    settings['OBLP_EDITOR_INTEGRATION_URL'] = f'http://{host}:18081/'
    assert configuration('SUITE', editor=True, env=settings) == {
        k: v for k, v in settings.items() if k.endswith(('URL', 'KEY'))}


@pytest.mark.parametrize('missing', ['OBLP_INTEGRATION_ALLOW_WRITES', 'SUITE',
                                    'OBLP_INTEGRATION_URL', 'OBLP_INTEGRATION_API_KEY',
                                    'OBLP_EDITOR_INTEGRATION_URL', 'OBLP_EDITOR_INTEGRATION_KEY'])
def test_required_gate_never_converts_missing_environment_to_pass(settings, missing):
    settings.pop(missing)
    settings['OBLP_OFFICIAL_REQUIRED'] = '1'
    with pytest.raises(MissingOfficialEnvironment) as error:
        configuration('SUITE', editor=True, env=settings)
    assert missing in str(error.value)
    assert 'fixture-secret' not in str(error.value)


def test_unrequested_gate_is_explicit_skip_not_pass():
    with pytest.raises(pytest.skip.Exception, match='NOT verified'):
        configuration(env={})


@pytest.mark.parametrize('failure', ['first-user', 'second-user', 'group', 'bridge', 'REST', 'all'])
async def test_every_cleanup_failure_still_attempts_every_entity_and_close(failure):
    ledger = EntityLedger()
    first, second, group = ledger.user(), ledger.user(), ledger.group()
    calls = []
    class Rest:
        async def delete_user(self, subject):
            label = 'first-user' if subject == first else 'second-user'
            calls.append(label)
            if failure in (label, 'all'):
                raise RuntimeError('SECRET remote payload')
        async def delete_group(self, subject):
            assert subject == group
            calls.append('group')
            if failure in ('group', 'all'):
                raise RuntimeError('SECRET remote payload')
    def closer(label):
        async def close():
            calls.append(label)
            if failure in (label, 'all'):
                raise RuntimeError('SECRET remote payload')
        return close
    with pytest.raises(CleanupResidualError) as error:
        await ledger.cleanup(Rest(), closers=[('bridge', closer('bridge')), ('REST', closer('REST'))])
    assert calls == ['first-user', 'second-user', 'group', 'bridge', 'REST']
    assert 'SECRET' not in str(error.value) and 'payload' not in str(error.value)
    assert not ledger._cleaned
    assert (first in ledger.users) == (failure in ('first-user', 'all'))
    assert (second in ledger.users) == (failure in ('second-user', 'all'))
    assert (group in ledger.groups) == (failure in ('group', 'all'))


async def test_uncertain_write_registered_before_failure_and_residual_can_be_retried():
    ledger = EntityLedger()
    subject, group = ledger.user(), ledger.group()
    rest = AsyncMock()
    rest.delete_user.side_effect = RuntimeError('unknown write outcome')
    with pytest.raises(CleanupResidualError):
        await ledger.cleanup(rest)
    rest.delete_user.assert_awaited_once_with(subject)
    rest.delete_group.assert_awaited_once_with(group)
    rest.delete_user.side_effect = None
    await ledger.cleanup(rest)
    assert not ledger.users and not ledger.groups and ledger._cleaned
    assert rest.delete_group.await_count == 1


async def test_official_404_means_absent_not_residual():
    ledger = EntityLedger()
    ledger.user(); ledger.group()
    rest = AsyncMock()
    rest.delete_user.side_effect = BackendHTTPError(404)
    rest.delete_group.side_effect = BackendHTTPError(404)
    await ledger.cleanup(rest)
    assert ledger._cleaned


@pytest.mark.parametrize('name', ['default', '_oblp_builtin_envsuperusers', 'foreign', 'oblpBAD', 'oblp/evil'])
def test_no_unknown_or_reserved_bulk_group_cleanup(name):
    ledger = EntityLedger()
    with pytest.raises(ValueError):
        ledger.track_group(name)
    assert not ledger.groups


async def test_retained_session_requires_explicit_cleanup_even_on_scope_error():
    cleanup = AsyncMock()
    session = {'sessionId': 'SECRET', 'snapshot': {'private': 'payload'}}
    lease = PageSessionLease(session, cleanup)
    assert 'SECRET' not in repr(lease) and 'payload' not in repr(lease)
    with pytest.raises(CleanupResidualError, match='explicit cleanup'):
        async with lease:
            raise RuntimeError('probe failure')
    cleanup.assert_awaited_once()
    assert lease.cleaned and not session


async def test_retained_session_explicit_cleanup_is_accepted():
    cleanup = AsyncMock()
    session = {'sessionId': 'SECRET'}
    async with PageSessionLease(session, cleanup) as lease:
        await lease.cleanup()
    cleanup.assert_awaited_once()
    assert lease.cleaned and not session


@pytest.mark.parametrize('unknown', ['users', 'groups', 'tracks', 'marker', 'default'])
async def test_builtin_preflight_refuses_unknown_business_objects_without_mutation(settings, unknown):
    settings.update({'OBLP_INTEGRATION_ALLOW_BUILTIN_RESET': '1',
                     'OBLP_OFFICIAL_ISOLATED_DB': '1', 'OBLP_OFFICIAL_EXCLUSIVE_RUNTIME': '1',
                     'OBLP_OFFICIAL_PROBE_GROUP': 'oblp' + 'a' * 20,
                     'OBLP_OFFICIAL_PROBE_NODE': 'test.official.probe.' + 'b' * 32})
    rest = AsyncMock()
    rest.list_users.return_value = ['unknown-user'] if unknown == 'users' else []
    rest.list_groups.return_value = ['default', settings['OBLP_OFFICIAL_PROBE_GROUP']] + (['business'] if unknown == 'groups' else [])
    rest.list_tracks.return_value = ['business-track'] if unknown == 'tracks' else []
    async def nodes(kind, name):
        if name == 'default':
            return [PermissionNode('business.*')] if unknown == 'default' else []
        return [PermissionNode('wrong' if unknown == 'marker' else settings['OBLP_OFFICIAL_PROBE_NODE'])]
    rest.get_nodes.side_effect = nodes
    with pytest.raises(UnsafeOfficialTarget):
        await builtin_preflight(rest, users=[], groups=[], env=settings)
    rest.delete_user.assert_not_awaited(); rest.delete_group.assert_not_awaited()
    rest.remove_nodes.assert_not_awaited(); rest.add_nodes.assert_not_awaited()


async def test_bootstrap_forwarder_refuses_unknown_mutation():
    rest = AsyncMock()
    guarded = ExactBootstrapClient(rest, {'known'}, {'oblpowned'}, '_oblp_builtin_envsuperusers')
    with pytest.raises(UnsafeOfficialTarget):
        await guarded.remove_nodes('user', 'unknown', [])
    with pytest.raises(UnsafeOfficialTarget):
        await guarded.delete_group('business')
    rest.remove_nodes.assert_not_awaited(); rest.delete_group.assert_not_awaited()


def test_required_gate_canonical_environment_name():
    with pytest.raises(MissingOfficialEnvironment):
        configuration(env={'OBLP_REQUIRE_REAL_TESTS': '1'})


async def test_retained_session_cleanup_failure_is_not_success():
    cleanup = AsyncMock(side_effect=RuntimeError('fixture failure'))
    lease = PageSessionLease({'sessionId': 'SECRET'}, cleanup)
    with pytest.raises(RuntimeError):
        await lease.cleanup()
    assert not lease.cleaned


@pytest.mark.parametrize('status,reason', [
    (429, 'PUBLIC_RATE_LIMIT_429'), (502, 'PUBLIC_SERVICE_UNAVAILABLE'),
    (503, 'PUBLIC_SERVICE_UNAVAILABLE'), (504, 'PUBLIC_SERVICE_UNAVAILABLE'),
])
def test_public_service_blocked_has_only_static_safe_status_evidence(status, reason):
    error = PublicServiceBlocked(status)
    assert type(error) is PublicServiceBlocked and isinstance(error, RuntimeError)
    assert type(error).__module__ == 'tests.official.harness'
    assert vars(error) == {'http_status': status, 'reason': reason}
    assert error.evidence == {'reason': reason, 'http_status': status}
    evidence = error.evidence
    evidence['reason'] = 'private-payload'
    assert error.evidence['reason'] == reason
    assert error.args == ('Official public service blocked',)
    assert str(error) == 'Official public service blocked'
    assert not hasattr(error, 'unknown_outcome')


class StatusIntSubclass(int):
    pass


@pytest.mark.parametrize('status', [True, False, 429.0, '429', None, 200, 401, 403, 404,
                                    500, 501, 505, -1, StatusIntSubclass(503),
                                    {'status': 503, 'body': 'private-payload'}])
def test_public_service_blocked_constructor_rejects_nonexact_or_disallowed_status(status):
    with pytest.raises(ValueError) as error:
        PublicServiceBlocked(status)
    assert str(error.value) == 'Invalid public service blocked status'
    assert 'private' not in str(error.value)
