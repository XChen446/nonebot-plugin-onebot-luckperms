"""Actual official bridge with argument permissions and membership checks enabled."""
import gzip,json,os
from uuid import uuid4
import aiohttp,pytest
from tests.official.harness import configuration, EntityLedger
from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient,PermissionNode,ContextSet
from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient,BridgeHTTPError

@pytest.mark.asyncio
async def test_enabled_argument_and_group_membership_preflight():
    configuration('OBLP_EDITOR_SECURITY_ALLOW_WRITES', editor=True)
    rest=LuckPermsClient(os.environ['OBLP_INTEGRATION_URL'],os.environ['OBLP_INTEGRATION_API_KEY'])
    bridge=EditorBridgeClient(os.environ['OBLP_EDITOR_INTEGRATION_URL'],os.environ['OBLP_EDITOR_INTEGRATION_KEY'],timeout=60)
    ledger=EntityLedger()
    owner,target=ledger.user(),ledger.user(); group=ledger.group('oblpsec')
    ctx=ContextSet()
    async def upload(session,nodes):
        proposal={'sessionId':session['sessionId'],'changes':[{'type':'user','id':target,'nodes':nodes}]}
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=60)) as wire:
            async with wire.post('https://usercontent.luckperms.net/post',allow_redirects=False,data=gzip.compress(json.dumps(proposal).encode()),headers={'Content-Type':'application/json','Content-Encoding':'gzip'}) as res:
                assert res.status in {200,201}
                return (await res.json())['key']
    try:
        await rest.create_group(group)
        await rest.add_nodes('user',owner,[PermissionNode('luckperms.*'),PermissionNode('luckperms.user.permission.set.test.forbidden',False)])
        await rest.add_nodes('user',target,[PermissionNode('test.sentinel')])
        # Even wildcard permission cannot substitute direct group membership.
        with pytest.raises(BridgeHTTPError) as membership:
            await bridge.create_session(owner,'900',ctx,{'type':'group','id':group},realtime=False)
        assert membership.value.status==403
        await rest.add_nodes('user',owner,[PermissionNode('group.'+group)])
        assert (await bridge.create_session(owner,'900',ctx,{'type':'group','id':group},realtime=False))['scope']['id']==group
        session=await bridge.create_session(owner,'900',ctx,{'type':'user','id':target},realtime=False)
        before=session['snapshot']['holders'][0]['nodes']
        code=await upload(session,before+[{'key':'test.allowed','value':True},{'key':'test.forbidden','value':True}])
        with pytest.raises(BridgeHTTPError) as argument:
            await bridge.apply(session['sessionId'],code,owner,'900',ctx)
        assert argument.value.status==403
        assert not any(n.key in {'test.allowed','test.forbidden'} for n in await rest.get_nodes('user',target))
        # Context-specific restriction also rejects before any partial write.
        await rest.add_nodes('user',owner,[PermissionNode('luckperms.user.permission.set.usecontext.tenant.red',False),PermissionNode('luckperms.usecontext.tenant.red',False)])
        session=await bridge.create_session(owner,'900',ctx,{'type':'user','id':target},realtime=False)
        before=session['snapshot']['holders'][0]['nodes']
        code=await upload(session,before+[{'key':'test.context','value':True,'context':{'tenant':'red'}}])
        with pytest.raises(BridgeHTTPError) as context:
            await bridge.apply(session['sessionId'],code,owner,'900',ctx)
        assert context.value.status==403
        assert not any(n.key=='test.context' for n in await rest.get_nodes('user',target))
    finally:
        await ledger.cleanup(rest, closers=[('bridge', bridge.close), ('REST', rest.close)])
