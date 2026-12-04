"""Explicit isolated official realtime acceptance; no simulated signature fallback."""
import json,os
from pathlib import Path
from uuid import uuid4
import pytest
from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient,PermissionNode,ContextSet
from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient

async def test_realtime_official_session_create():
    if os.environ.get('OBLP_REALTIME_ALLOW_WRITES')!='1':
        pytest.skip('Explicit isolated realtime acceptance authorization required')
    rest=LuckPermsClient(os.environ['OBLP_INTEGRATION_URL'],os.environ['OBLP_INTEGRATION_API_KEY'])
    bridge=EditorBridgeClient(os.environ['OBLP_EDITOR_INTEGRATION_URL'],os.environ['OBLP_EDITOR_INTEGRATION_KEY'],timeout=60)
    owner=str(uuid4())
    retained=False
    try:
        await rest.add_nodes('user',owner,[PermissionNode('luckperms.*')])
        health=await bridge.health()
        assert health['version']=='2' and health['mode']=='trust_realtime'
        session=await bridge.create_session(owner,'900',ContextSet.from_dict({'platform':'onebot_v11','user_id':'isolated','role':'member','bot_id':'900'}),{'type':'user','id':owner},('test.realtime.one','test.realtime.two'))
        assert session['realtime'] is True
        # Owner is deliberately retained only in an explicitly requested page probe;
        # normal tests clean their random principal below.
        if os.environ.get('OBLP_REALTIME_KEEP_PAGE_PROBE')=='1':
            Path('D:/.cache/oblp-realtime-test/page-session.json').write_text(json.dumps({'owner':owner,'session':session}),encoding='utf-8')
            retained=True
            print('Official realtime URL:',session['url'])
    finally:
        try:
            if not retained:
                await rest.delete_user(owner)
        finally:
            await bridge.close();await rest.close()
