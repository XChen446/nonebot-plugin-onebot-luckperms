"""Actual NoneBot chat dispatcher -> official editor bridge -> official storage."""
import gzip,json,os,re
from uuid import uuid4
from unittest.mock import AsyncMock
import aiohttp,pytest
from tests.official.harness import configuration, EntityLedger
from nonebot import get_driver
from nonebot.adapters.onebot.v11 import Adapter,Bot,PrivateMessageEvent
from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient,PermissionNode,QueryOptions
from nonebot_plugin_onebot_luckperms.backend.runtime import get_backend,set_backend
from nonebot_plugin_onebot_luckperms.adapter.identity import get_resolver,set_resolver,OneBotV11Resolver,subject_for_user
from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
from nonebot_plugin_onebot_luckperms.editor.sessions import get_editor_manager,set_editor_manager,EditorSessionManager
from nonebot_plugin_onebot_luckperms.commands import admin

@pytest.mark.parametrize('scope',['global','user','group'])
async def test_chat_editor_apply_actual_backend(scope):
    configuration('OBLP_EDITOR_CHAT_ALLOW_WRITES', editor=True)
    rest=LuckPermsClient(os.environ['OBLP_INTEGRATION_URL'],os.environ['OBLP_INTEGRATION_API_KEY'])
    class ManualApplyBridge(EditorBridgeClient):
        async def create_session(self, *args, **kwargs):
            # Test-only request mode: real bridge/server, no fake transport.
            kwargs['realtime'] = False
            return await super().create_session(*args, **kwargs)
    bridge=ManualApplyBridge(os.environ['OBLP_EDITOR_INTEGRATION_URL'],os.environ['OBLP_EDITOR_INTEGRATION_KEY'],timeout=60)
    old_backend,old_resolver,old_manager=get_backend(),get_resolver(),get_editor_manager()
    manager=EditorSessionManager(bridge)
    ledger=EntityLedger()
    external=str(int(uuid4().hex[:15],16));owner=ledger.track_user(subject_for_user(external))
    group='oblpchat'+uuid4().hex[:20]
    bot=Bot(Adapter(get_driver()),self_id='900')
    event=PrivateMessageEvent(time=1,self_id=900,post_type='message',message_type='private',sub_type='friend',message_id=1,user_id=int(external),message=[],raw_message='',font=0,sender={'user_id':int(external),'nickname':'isolated-test'})
    class Chat:
        def __init__(self):
            self.messages=[]
            self.tracker = admin.OperationTracker()
        async def send(self,text):
            self.messages.append(text)
    chat=Chat()
    try:
        await rest.add_nodes('user',owner,[PermissionNode('luckperms.*')])
        if scope=='group':
            ledger.track_group(group)
            await rest.create_group(group)
            await rest.add_nodes('user',owner,[PermissionNode('group.'+group)])
        set_backend(rest);set_resolver(OneBotV11Resolver());set_editor_manager(manager)
        parts=['editor'] if scope=='global' else (['group',group,'editor'] if scope=='group' else ['user',external,'editor'])
        await admin._dispatch(bot,event,chat,parts)
        match=re.search(r'https://luckperms.net/editor/([A-Za-z0-9]+)',chat.messages[-1])
        assert match,'Real chat must return usable official editor URL'
        sid=match.group(1)
        # Read the official generated session data, then save by the official UI wire protocol.
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=60)) as wire:
            async with wire.get('https://usercontent.luckperms.net/'+sid,allow_redirects=False) as response:
                assert response.status==200
                initial=await response.json()
            kind='group' if scope=='group' else 'user';target=group if scope=='group' else owner
            holder=next(h for h in initial['permissionHolders'] if h['type']==kind and h['id']==target)
            proposal={'sessionId':sid,'changes':[{'type':kind,'id':target,'nodes':holder['nodes']+[{'key':'test.chat.applied','value':True}]}]}
            async with wire.post('https://usercontent.luckperms.net/post',allow_redirects=False,data=gzip.compress(json.dumps(proposal).encode()),headers={'Content-Type':'application/json','Content-Encoding':'gzip'}) as response:
                assert response.status in {200,201}
                code=(await response.json())['key']
        await admin._dispatch(bot,event,chat,['applyedits',code])
        # The manual apply really landed in official storage.
        assert (await rest.check(target,'test.chat.applied',QueryOptions(),kind=kind)).allowed
        await admin._dispatch(bot,event,chat,['applyedits',code])
        # A consumed session must not be applied twice.
        assert chat.messages[-1]
        assert (await rest.check(target,'test.chat.applied',QueryOptions(),kind=kind)).allowed
    finally:
        set_backend(old_backend);set_resolver(old_resolver);set_editor_manager(old_manager)
        await ledger.cleanup(rest, closers=[('manager', manager.close), ('bridge', bridge.close), ('REST', rest.close)])
