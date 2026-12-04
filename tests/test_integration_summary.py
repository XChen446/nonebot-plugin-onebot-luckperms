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
    nodes = [f'test{i}' for i in range(9)]
    value = {'status': 'PASS', 'scope': 'LOCAL_E2E', 'passed': nodes, 'collection_only': False,
             'phases': [{'status': 'PASS', 'collected': nodes, 'passed': nodes, 'owned_cleanup': 'PASS', 'failures': []}]}
    value.update(updates)
    path = tmp_path / 'report.json'
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


def test_local_complete_is_not_full_project(tmp_path):
    value = summary.summarize(report(tmp_path))
    assert value['verified_complete'] and value['expected'] == 9
    assert value['scope'] != 'FULL_EDITOR_E2E'


def test_full_429_is_partial_not_green(tmp_path):
    path = report(tmp_path, status='INFRA_FAILURE', scope='FULL_EDITOR_E2E',
                  passed=[f'test{i}' for i in range(24)], phases=[{'owned_cleanup': 'PASS',
                  'passed': [f'test{i}' for i in range(24)], 'failures': [{'nodeid': 'rate_limit'}]}])
    value = summary.summarize(path)
    assert (value['passed'], value['failed'], value['not_run_or_unconfirmed']) == (24, 1, 3)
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
