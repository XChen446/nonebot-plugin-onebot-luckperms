package org.oblp.editorbridge;

import com.google.gson.*;
import java.lang.reflect.*;
import java.security.*;
import java.time.Instant;
import java.util.*;
import me.lucko.luckperms.common.node.utils.NodeJsonSerializer;
import me.lucko.luckperms.common.webeditor.socket.SignatureAlgorithm;
import net.luckperms.api.context.ImmutableContextSet;
import net.luckperms.api.node.Node;

/** build.ps1 runs this main explicitly for each selected exact profile.
 * Crypto and node cases invoke real selected LP implementations, without network.
 * Reflection cases isolate private session state; no fake signature, permission
 * calculator or storage is used. They are NOT socket/official-storage E2E.
 */
public final class RealtimeSafetyTests {
    static int checks;
    static void check(boolean ok,String label){checks++;if(!ok)throw new AssertionError(label);}
    static JsonObject json(String raw){return JsonParser.parseString(raw).getAsJsonObject();}
    static String frame(String raw,String signature){JsonObject out=new JsonObject();out.addProperty("msg",raw);out.addProperty("signature",signature);return out.toString();}
    static void rejects(Runnable action,int http,String code){try{action.run();throw new AssertionError("Expected "+code);}catch(BridgeError e){check(e.http==http&&e.code.equals(code),"Expected "+http+"/"+code+", got "+e.http+"/"+e.code);}}
    static Node node(String raw){return NodeJsonSerializer.deserializeNode(json(raw));}
    static Node trust(PublicKey key)throws Exception{String hash=Base64.getEncoder().encodeToString(MessageDigest.getInstance("SHA-1").digest(key.getEncoded()));return me.lucko.luckperms.common.node.types.Meta.builder("lp-editor-key",hash).build();}

    static void cryptoAndPin()throws Exception {
        var algorithm=SignatureAlgorithm.INSTANCE;var keys=algorithm.generateKeyPair();var other=algorithm.generateKeyPair();
        var decoded=algorithm.parsePublicKey(Base64.getEncoder().encodeToString(keys.getPublic().getEncoded()));
        Map<String,RealtimeEditor.AttemptPin> pins=new HashMap<>();
        RealtimeEditor.pinAttempt(pins,"abcd-0123","Generation1",keys.getPublic());
        var original=pins.get("abcd-0123");
        for(int i=0;i<4;i++)RealtimeEditor.pinAttempt(pins,"abcd-0123","Generation1",decoded);
        check(pins.size()==1&&pins.get("abcd-0123")==original,"Same decoded key is idempotent");
        int[] sideEffects={0};
        rejects(()->{RealtimeEditor.pinAttempt(pins,"abcd-0123","Generation1",other.getPublic());sideEffects[0]++;},403,"nonce_key_mismatch");
        rejects(()->{RealtimeEditor.pinAttempt(pins,"abcd-0123","Generation2",decoded);sideEffects[0]++;},403,"nonce_generation_mismatch");
        check(sideEffects[0]==0&&pins.get("abcd-0123")==original,"Pin rejects before subsequent handler side effects");
        for(int i=1;i<64;i++)RealtimeEditor.pinAttempt(pins,String.format("%04x-0123",i),"Generation1",decoded);
        rejects(()->RealtimeEditor.pinAttempt(pins,"ffff-0123","Generation1",decoded),400,"attempt_limit");
        RealtimeEditor.pinAttempt(pins,"abcd-0123","Generation1",decoded);
        check(pins.size()==64,"Existing pin remains idempotent at capacity");
        for(String raw:List.of("{\"type\":\"ping\",\"time\":1}","{\"type\":\"connected\",\"ok\":true}","{\"type\":\"change-request\",\"code\":\"Proposal1\"}")){
            String signature=algorithm.sign(keys.getPrivate(),raw);
            check(RealtimeEditor.verifiedFrame(frame(raw,signature),decoded,"Generation1").equals(json(raw)),"Valid official signature");
            rejects(()->RealtimeEditor.verifiedFrame(frame(raw,signature),null,"Generation1"),403,"invalid_signature");
            rejects(()->RealtimeEditor.verifiedFrame(frame(raw+" ",signature),decoded,"Generation1"),403,"invalid_signature");
            rejects(()->RealtimeEditor.verifiedFrame(frame(raw,signature),other.getPublic(),"Generation1"),403,"invalid_signature");
            byte[] bytes=Base64.getDecoder().decode(signature);bytes[0]^=1;String tampered=Base64.getEncoder().encodeToString(bytes);
            rejects(()->RealtimeEditor.verifiedFrame(frame(raw,tampered),decoded,"Generation1"),403,"invalid_signature");
        }
        String hello="{\"type\":\"hello\",\"sessionId\":\"Generation1\"}";
        check(RealtimeEditor.verifiedFrame(frame(hello,"unsigned"),null,"Generation1").equals(json(hello)),"HELLO exception still binds exact session");
        rejects(()->RealtimeEditor.verifiedFrame(frame(hello,"unsigned"),null,"Generation2"),403,"socket_session_mismatch");
        rejects(()->RealtimeEditor.verifiedFrame(frame("{\"type\":\"hello\",\"sessionId\":42}","unsigned"),null,"Generation1"),400,"socket_field_type_sessionId");
        rejects(()->RealtimeEditor.verifiedFrame("{\"msg\":\"x\",\"signature\":\"s\",\"extra\":true}",null,"Generation1"),400,"socket_schema_outer");
    }

    static void exactRebase()throws Exception {
        var key=SignatureAlgorithm.INSTANCE.generateKeyPair().getPublic();Node trusted=trust(key);
        Node ordinary=node("{\"key\":\"test.realtime.sentinel\",\"value\":true}");
        Node oldTrust=me.lucko.luckperms.common.node.types.Meta.builder("lp-editor-key","old").build();
        Node contextual=node("{\"key\":\"meta.lp-editor-key.contextual\",\"value\":true,\"context\":{\"server\":\"alpha\"}}");
        Node temporary=node("{\"key\":\"meta.lp-editor-key.temporary\",\"value\":true,\"expiry\":4000000000}");
        Node falseMeta=node("{\"key\":\"meta.lp-editor-key.false\",\"value\":false}");
        Node unrelated=node("{\"key\":\"meta.other.retained\",\"value\":true}");
        Set<Node> wire=Set.of(ordinary,oldTrust,contextual,temporary,falseMeta,unrelated);
        Set<Node> effective=Set.of(ordinary,trusted,contextual,temporary,falseMeta,unrelated);
        check(OfficialEditorEngine.trustMeta(trusted),"NORMAL permanent true empty-context key");
        for(Node n:List.of(contextual,temporary,falseMeta,unrelated,ordinary))check(!OfficialEditorEngine.trustMeta(n),"Only exact trust metadata is projected");
        OfficialEditorEngine.validateTrustDelta(wire,effective,key);check(true,"Exact key replacement delta");
        check(OfficialEditorEngine.rebaseTarget(wire,wire,effective).equals(effective),"Only trusted meta is rebased");
        for(Node preserved:List.of(ordinary,contextual,temporary,falseMeta,unrelated)){
            Set<Node> mutated=new HashSet<>(effective);mutated.remove(preserved);
            rejects(()->OfficialEditorEngine.validateTrustDelta(wire,mutated,key),409,"trust_side_effect_conflict");
        }
        Set<Node> extra=new HashSet<>(effective);extra.add(node("{\"key\":\"test.realtime.external\",\"value\":true}"));
        rejects(()->OfficialEditorEngine.validateTrustDelta(wire,extra,key),409,"trust_side_effect_conflict");
        rejects(()->OfficialEditorEngine.validateTrustDelta(wire,effective,SignatureAlgorithm.INSTANCE.generateKeyPair().getPublic()),409,"trust_side_effect_conflict");
        Set<Node> duplicated=new HashSet<>(effective);duplicated.add(oldTrust);
        rejects(()->OfficialEditorEngine.validateTrustDelta(wire,duplicated,key),409,"trust_side_effect_conflict");
        for(Set<Node> target:List.of(effective,OfficialEditorEngine.withoutTrust(wire),duplicated))rejects(()->OfficialEditorEngine.rebaseTarget(target,wire,effective),403,"trust_meta_tampered");
        // A legitimate ordinary edit must survive rebase for later official permission checks.
        Set<Node> proposal=new HashSet<>(wire);proposal.remove(ordinary);Node added=node("{\"key\":\"test.realtime.allowed\",\"value\":true}");proposal.add(added);
        Set<Node> rebased=OfficialEditorEngine.rebaseTarget(proposal,wire,effective);
        check(rebased.contains(added)&&!rebased.contains(ordinary)&&rebased.contains(trusted)&&rebased.contains(contextual),"Rebase is not a whole-baseline refresh");
        check(wire.contains(oldTrust)&&!wire.contains(trusted)&&proposal.contains(oldTrust),"Inputs are not mutated");
    }

    static Field field(Class<?> type,String name)throws Exception{Field f=type.getDeclaredField(name);f.setAccessible(true);return f;}
    static Object invoke(Method m,Object target,Object... args){try{return m.invoke(target,args);}catch(InvocationTargetException e){if(e.getCause() instanceof RuntimeException r)throw r;throw new AssertionError(e.getCause());}catch(ReflectiveOperationException e){throw new AssertionError(e);}}
    @SuppressWarnings("unchecked")
    static void sessionStateFixture()throws Exception {
        // No backend fake grants: only pre-authorization private bound/valid guards.
        OfficialEditorEngine engine=new OfficialEditorEngine(null);
        try {
            Class<?> session=Class.forName("org.oblp.editorbridge.OfficialEditorEngine$Session");
            var ctor=session.getDeclaredConstructor(UUID.class,String.class,ImmutableContextSet.class,JsonObject.class,Map.class);ctor.setAccessible(true);
            UUID owner=UUID.randomUUID();Object old=ctor.newInstance(owner,"bot900",me.lucko.luckperms.common.context.ImmutableContextSetImpl.EMPTY,json("{\"type\":\"user\",\"id\":\""+owner+"\"}"),Map.of());
            field(session,"code").set(old,"Generation1");field(session,"currentCode").set(old,"Generation1");
            var binding=session.getDeclaredMethod("binding");binding.setAccessible(true);Object id=invoke(binding,old);
            Map<Object,Object> current=(Map<Object,Object>)field(OfficialEditorEngine.class,"currentSessions").get(engine);current.put(id,old);
            Map<String,Object> sessions=(Map<String,Object>)field(OfficialEditorEngine.class,"sessions").get(engine);sessions.put("Generation1",old);
            Method valid=OfficialEditorEngine.class.getDeclaredMethod("valid",session);valid.setAccessible(true);
            Method bound=OfficialEditorEngine.class.getDeclaredMethod("bound",JsonObject.class,boolean.class);bound.setAccessible(true);
            JsonObject body=json("{\"sessionId\":\"Generation1\",\"owner\":\""+owner+"\",\"botId\":\"bot900\"}");
            check(invoke(bound,engine,body,true)==old&&(boolean)invoke(valid,engine,old),"Current binding accepted before permission checks");
            JsonObject foreign=body.deepCopy();foreign.addProperty("botId","bot901");rejects(()->invoke(bound,engine,foreign,true),403,"session_identity_mismatch");
            JsonObject other=body.deepCopy();other.addProperty("owner",UUID.randomUUID().toString());rejects(()->invoke(bound,engine,other,true),403,"session_identity_mismatch");
            JsonObject unknown=body.deepCopy();unknown.addProperty("sessionId","Unknown1");rejects(()->invoke(bound,engine,unknown,true),404,"unknown_session");
            Object next=ctor.newInstance(owner,"bot900",me.lucko.luckperms.common.context.ImmutableContextSetImpl.EMPTY,json("{\"type\":\"global\"}"),Map.of());current.put(id,next);
            check(!(boolean)invoke(valid,engine,old),"Old generation invalidated by identity of current session");
            rejects(()->invoke(bound,engine,body,true),409,"session_not_ready");current.put(id,old);
            for(String status:List.of("applying","completed","failed","unknown")){field(session,"status").set(old,status);rejects(()->invoke(bound,engine,body,true),409,"session_not_ready");}
            field(session,"status").set(old,"ready");field(session,"expires").setLong(old,Instant.now().getEpochSecond()-1);
            rejects(()->invoke(bound,engine,body,true),410,"session_expired");check(!(boolean)invoke(valid,engine,old),"Expired realtime boundary invalid");
            field(session,"expires").setLong(old,Instant.now().getEpochSecond()+300);engine.close();check(!(boolean)invoke(valid,engine,old),"Unloaded boundary invalid");
        } finally {engine.close();}
    }
    public static void main(String[] args)throws Exception{cryptoAndPin();exactRebase();sessionStateFixture();System.out.println("PASS "+checks+" realtime safety checks (real LP crypto/node; private state fixture is not E2E)");}
}
