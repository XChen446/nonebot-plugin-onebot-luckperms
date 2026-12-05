"""Controlled immutable snapshots; no backend engine or remote diagnostics."""
from dataclasses import FrozenInstanceError, replace

import pytest

from nonebot_plugin_onebot_luckperms.faults import (
    Fault, CheckResult, OperationResult, BRIDGE_CODE_CATEGORIES,
)
from nonebot_plugin_onebot_luckperms.message import format_fault, report_fault


def test_rate_limited_is_a_registered_bridge_code():
    assert BRIDGE_CODE_CATEGORIES['rate_limited'] == 'unavailable'
    assert format_fault(Fault('unavailable', 'apply', 'bridge', 429, 'rate_limited')) == 'backend_unavailable'


@pytest.mark.parametrize('kwargs', [
    {'category': 'secret'}, {'source': 'secret'}, {'phase': 'secret'},
    {'status': True}, {'status': 99}, {'status': 600}, {'status': '403'},
    {'code': 'Bearer SECRET'}, {'code': 'unknown_code'}, {'attempts': True},
    {'requests': -1}, {'attempts': 1.5},
])
def test_fault_rejects_uncontrolled_fields(kwargs):
    with pytest.raises(ValueError):
        Fault(**dict({'category': 'transport', 'phase': 'read', 'source': 'rest'}, **kwargs))


@pytest.mark.parametrize('retry_after', [True, False, -1, -0.5, float('nan'), float('inf'),
                                         float('-inf'), '30', [], {}, 1 + 0j])
def test_fault_rejects_uncontrolled_retry_after(retry_after):
    with pytest.raises(ValueError):
        Fault('unavailable', 'apply', 'bridge', retry_after=retry_after)


@pytest.mark.parametrize('retry_after', [0, 0.0, 1, 2.5, 30.0, 172800, 2147483647])
def test_fault_accepts_finite_non_negative_retry_after(retry_after):
    assert Fault('unavailable', 'apply', 'bridge', retry_after=retry_after).retry_after == retry_after
    # The advisory field is trailing, so the six established fields stay positional.
    assert Fault('unavailable', 'apply', 'bridge', 429, 'rate_limited', 1, 2).retry_after is None
    assert Fault('unavailable', 'apply', 'bridge').retry_after is None


def test_snapshots_copy_collections_and_are_immutable():
    fault = Fault('transport', 'read', 'rest', requests=1)
    with pytest.raises(FrozenInstanceError):
        fault.category = 'internal'
    raw = {'node': 'undefined'}
    check = CheckResult(False, raw, fault)
    raw['node'] = 'true'
    assert check.decision_results['node'] == 'undefined'
    with pytest.raises(TypeError):
        check.decision_results['node'] = 'true'
    with pytest.raises(ValueError):
        CheckResult(True, {}, fault)
    result = OperationResult('completed', True, ['write'], secondary=[fault])
    assert result.completed_steps == ('write',) and result.secondary == (fault,)
    assert replace(result, delivery='failed').outcome == 'completed'
    for kwargs in ({'outcome': 'unknown', 'write_attempted': False},
                   {'outcome': 'not_started', 'write_attempted': True},
                   {'outcome': 'completed', 'write_attempted': 1},
                   {'outcome': 'completed', 'write_attempted': False, 'completed_steps': ['SECRET']}):
        with pytest.raises(ValueError):
            OperationResult(**kwargs)


def test_outcome_and_boundary_outrank_category():
    fault = Fault('backend_auth', 'preread', 'rest', status=403)
    assert format_fault(fault, OperationResult('not_started', False, fault=fault)) == 'backend_auth_failed'
    assert format_fault(fault, OperationResult('unknown', True, fault=fault)) == 'write_unknown'
    assert format_fault(fault, OperationResult('partial', True, ('remove',), fault)) == 'operation_partial'
    assert format_fault(fault, OperationResult('completed', True, delivery='failed')) == 'delivery_failed'
    assert format_fault(Fault('transport', 'open', 'bridge'), OperationResult('not_started', False)) == 'backend_unavailable'


def test_report_uses_only_fixed_scalars(monkeypatch):
    from nonebot_plugin_onebot_luckperms import message
    records = []
    monkeypatch.setattr(message.logger, 'warning', lambda text, *args: records.append(text.format(*args)))
    fault = Fault('http', 'verify', 'bridge', status=409, code='snapshot_conflict', attempts=1)
    report_fault(fault, OperationResult('unknown', True, fault=fault))
    assert 'category=http' in records[0] and 'phase=verify' in records[0]
    assert 'outcome=unknown' in records[0] and 'write_attempted=True' in records[0]
    class Trap(Exception):
        def __str__(self):
            raise AssertionError('must not stringify')
        def __repr__(self):
            raise AssertionError('must not repr')
    with pytest.raises(TypeError):
        report_fault(Trap())


@pytest.mark.parametrize('error_type', [RuntimeError, ValueError])
def test_report_sink_failure_does_not_replace_result(monkeypatch, error_type):
    from nonebot_plugin_onebot_luckperms import message
    calls = []
    def broken(*args):
        calls.append(args)
        raise error_type('SECRET sink')
    monkeypatch.setattr(message.logger, 'warning', broken)
    fault = Fault('transport', 'write', 'rest')
    result = OperationResult('unknown', True, fault=fault)
    assert report_fault(fault, result) is None
    assert len(calls) == 1 and result.fault is fault and result.outcome == 'unknown'
