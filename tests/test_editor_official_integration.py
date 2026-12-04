"""Opt-in actual official bytebin + Java bridge acceptance (not page automation)."""
import gzip
import json
import os
from uuid import uuid4

import aiohttp
import pytest
from tests.official.harness import configuration, EntityLedger
from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient, PermissionNode, ContextSet, QueryOptions
from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient, BridgeHTTPError

@pytest.mark.asyncio
async def test_official_editor_manual_apply_and_replay():
    configuration('OBLP_EDITOR_INTEGRATION_ALLOW_WRITES', editor=True)
    rest = LuckPermsClient(os.environ['OBLP_INTEGRATION_URL'], os.environ['OBLP_INTEGRATION_API_KEY'])
    bridge = EditorBridgeClient(os.environ['OBLP_EDITOR_INTEGRATION_URL'], os.environ['OBLP_EDITOR_INTEGRATION_KEY'], timeout=60)
    ledger = EntityLedger()
    owner, target = ledger.user(), ledger.user()
    ctx = ContextSet.from_dict({'platform':'onebot_v11','bot_id':'900','role':'member'})
    try:
        await rest.add_nodes('user',owner,[PermissionNode('luckperms.*')])
        await rest.add_nodes('user',target,[PermissionNode('test.editor.sentinel')])
        session = await bridge.create_session(owner,'900',ctx,{'type':'user','id':target},('test.editor.apply',), realtime=False)
        holder = session['snapshot']['holders'][0]
        proposal = {'sessionId':session['sessionId'],'changes':[{'type':'user','id':target,'nodes':holder['nodes']+[{'key':'test.editor.apply','value':True,'type':'permission'}]}]}
        # Exactly the official frontend's manual-save protocol, real remote bytebin.
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=60)) as wire:
            async with wire.post('https://usercontent.luckperms.net/post',allow_redirects=False,data=gzip.compress(json.dumps(proposal).encode()),headers={'Content-Type':'application/json','Content-Encoding':'gzip'}) as response:
                assert response.status in {200,201}, f'Official proposal upload HTTP {response.status}'
                code=(await response.json())['key']
        result=await bridge.apply(session['sessionId'],code,owner,'900',ctx)
        assert result['status']=='applied'
        assert (await rest.check(target,'test.editor.apply',QueryOptions())).allowed
        assert (await rest.check(target,'test.editor.sentinel',QueryOptions())).allowed
        with pytest.raises(BridgeHTTPError) as replay:
            await bridge.apply(session['sessionId'],code,owner,'900',ctx)
        assert replay.value.status == 409
    finally:
        await ledger.cleanup(rest, closers=[('bridge', bridge.close), ('REST', rest.close)])
