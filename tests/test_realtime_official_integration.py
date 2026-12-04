"""Explicit isolated official realtime acceptance; no simulated signature fallback.

A retained page probe must use the in-memory PageSessionLease contract in the
same caller scope. This acceptance test cannot leave credentials/session data
on disk or orphan a principal. KEEP_PAGE_PROBE requires interactive pytest -s,
OBLP_REALTIME_PAGE_CLEANUP_ACK=1 and mandatory cleanup on normal/exception exit.
"""
import os
import sys
import webbrowser
import pytest
from tests.official.harness import isolated_clients, PageSessionLease
from nonebot_plugin_onebot_luckperms.backend import PermissionNode, ContextSet


async def test_realtime_official_session_create():
    interactive = os.environ.get('OBLP_REALTIME_KEEP_PAGE_PROBE') == '1'
    if interactive and (not sys.stdin.isatty() or os.environ.get('OBLP_REALTIME_PAGE_CLEANUP_ACK') != '1'):
        pytest.fail('Page probe requires interactive pytest -s and OBLP_REALTIME_PAGE_CLEANUP_ACK=1; cleanup on exit is mandatory', pytrace=False)
    async with isolated_clients('OBLP_REALTIME_ALLOW_WRITES') as (rest, bridge, ledger):
        owner = ledger.user()
        await rest.add_nodes('user', owner, [PermissionNode('luckperms.*')])
        health = await bridge.health()
        assert health['version'] == '2' and health['mode'] == 'trust_realtime'
        session = await bridge.create_session(
            owner, '900', ContextSet.from_dict({'platform': 'onebot_v11', 'user_id': 'isolated',
                                               'role': 'member', 'bot_id': '900'}),
            {'type': 'user', 'id': owner}, ('test.realtime.one', 'test.realtime.two'), realtime=True)
        assert session['realtime'] is True
        if interactive:
            async with PageSessionLease(session, lambda: ledger.cleanup(rest)) as lease:
                # Open the real page without printing/persisting its session key or payload.
                try:
                    if not webbrowser.open(session['url']):
                        pytest.fail('Could not open official page probe', pytrace=False)
                    input('Finish the isolated page probe, then press Enter to withdraw owner permissions and clean up: ')
                finally:
                    await lease.cleanup()
