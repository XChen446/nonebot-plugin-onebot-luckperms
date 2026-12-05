package org.oblp.editorbridge;
import com.google.gson.*;
import java.net.*;
import java.net.http.*;
import java.util.*;
import me.lucko.luckperms.common.model.PermissionHolderIdentifier;
import me.lucko.luckperms.common.node.utils.NodeJsonSerializer;
import me.lucko.luckperms.common.sender.Sender;
import me.lucko.luckperms.common.command.access.CommandPermission;
import me.lucko.luckperms.common.plugin.LuckPermsPlugin;
import net.luckperms.api.node.Node;
import net.luckperms.api.util.Tristate;
import net.kyori.adventure.text.Component;

public final class BridgeTests {
 static int checks=0;
 static void check(boolean b){checks++;if(!b)throw new AssertionError("check "+checks);}
 static JsonObject json(String s){return JsonParser.parseString(s).getAsJsonObject();}
 static void rejects(Runnable f,int http){try{f.run();throw new AssertionError("expected rejection");}catch(BridgeError e){check(e.http==http);}}
 static String frame(String raw,String signature){JsonObject o=new JsonObject();o.addProperty("msg",raw);o.addProperty("signature",signature);return o.toString();}
 static class TestSender implements Sender {
  Set<String> grants=new HashSet<>();String checked;
  public LuckPermsPlugin getPlugin(){return null;}public String getName(){return "test";}public UUID getUniqueId(){return UUID.fromString("12345678-1234-1234-1234-123456789012");}
  public void sendMessage(Component c){}public Tristate getPermissionValue(String p){checked=p;return grants.contains(p)?Tristate.TRUE:Tristate.FALSE;}public boolean hasPermission(String p){return getPermissionValue(p)==Tristate.TRUE;}public boolean hasPermission(CommandPermission p){return hasPermission(p.getPermission());}public void performCommand(String c){throw new UnsupportedOperationException();}public boolean isConsole(){return false;}
 }
 public static void main(String[] args)throws Exception {
  int[] lifecycle={0,0};
  RealtimeEditor.closeInitialized(false,()->{throw new AssertionError("Half-initialized socket must not close");},()->lifecycle[1]++);check(lifecycle[1]==1);
  RealtimeEditor.closeInitialized(true,()->lifecycle[0]++,()->lifecycle[1]++);check(lifecycle[0]==1&&lifecycle[1]==2);
  RealtimeEditor.closeInitialized(true,()->{throw new IllegalStateException("fixture close failure");},()->lifecycle[1]++);check(lifecycle[1]==3);
  check(OfficialEditorEngine.trustNonce(json("{\"nonce\":\"a1b2-c3d4\"}")).equals("a1b2-c3d4"));
  for(String invalid:List.of("abcdef12","A1B2-C3D4","a1b2-c3d4;cmd","a1b2-c3d4\n","../nonce","a1b2-c3d")) {JsonObject n=new JsonObject();n.addProperty("nonce",invalid);rejects(()->OfficialEditorEngine.trustNonce(n),400);}
  rejects(()->OfficialEditorEngine.opaque(json("{\"code\":\"a1b2-c3d4\"}"),"code"),400);
  var algorithm=me.lucko.luckperms.common.webeditor.socket.SignatureAlgorithm.INSTANCE;var keys=algorithm.generateKeyPair();
  Map<String,RealtimeEditor.AttemptPin> pins=new HashMap<>();Map<String,java.security.PublicKey> officialPending=new HashMap<>();
  Runnable originalHello=()->officialPending.put("a1b2-c3d4",keys.getPublic());
  RealtimeEditor.pinAttempt(pins,"a1b2-c3d4","Gen1",keys.getPublic());originalHello.run();check(officialPending.get("a1b2-c3d4").equals(keys.getPublic()));
  RealtimeEditor.pinAttempt(pins,"a1b2-c3d4","Gen1",algorithm.parsePublicKey(Base64.getEncoder().encodeToString(keys.getPublic().getEncoded())));originalHello.run();check(pins.size()==1);
  var otherKey=algorithm.generateKeyPair().getPublic();rejects(()->{RealtimeEditor.pinAttempt(pins,"a1b2-c3d4","Gen1",otherKey);officialPending.put("a1b2-c3d4",otherKey);},403);check(officialPending.get("a1b2-c3d4").equals(keys.getPublic()));
  rejects(()->RealtimeEditor.pinAttempt(pins,"a1b2-c3d4","Gen2",keys.getPublic()),403);check(pins.get("a1b2-c3d4").generation().equals("Gen1"));
  String ping="{\"type\":\"ping\",\"time\":1}";String signed=algorithm.sign(keys.getPrivate(),ping);
  check(RealtimeEditor.verifiedFrame(frame(ping,signed),keys.getPublic(),"Current1").get("type").getAsString().equals("ping"));
  rejects(()->RealtimeEditor.verifiedFrame(frame(ping,signed),null,"Current1"),403);
  rejects(()->RealtimeEditor.verifiedFrame(frame(ping.replace("1","2"),signed),keys.getPublic(),"Current1"),403);
  rejects(()->RealtimeEditor.verifiedFrame(frame(ping,signed),algorithm.generateKeyPair().getPublic(),"Current1"),403);
  String hello="{\"type\":\"hello\",\"sessionId\":\"Current1\"}";
  check(RealtimeEditor.verifiedFrame(frame(hello,"unsigned"),null,"Current1").has("sessionId"));
  rejects(()->RealtimeEditor.verifiedFrame(frame(hello,"unsigned"),null,"Old1"),403);
  rejects(()->RealtimeEditor.verifiedFrame("{\"msg\":\"x\",\"msg\":\"y\",\"signature\":\"s\"}",null,"Current1"),400);
  check(RealtimeEditor.cleanBrowser("browser\n\u0000x").equals("browserx"));
  String hash=Base64.getEncoder().encodeToString(java.security.MessageDigest.getInstance("SHA-1").digest(keys.getPublic().getEncoded()));
  Node trust=me.lucko.luckperms.common.node.types.Meta.builder("lp-editor-key",hash).build();Node ordinary=NodeJsonSerializer.deserializeNode(json("{\"key\":\"test.safe\",\"value\":true}"));
  Set<Node> before=Set.of(ordinary),after=Set.of(ordinary,trust);
  OfficialEditorEngine.validateTrustDelta(before,after,keys.getPublic());check(true);
  rejects(()->OfficialEditorEngine.validateTrustDelta(before,Set.of(trust),keys.getPublic()),409);
  rejects(()->OfficialEditorEngine.validateTrustDelta(before,after,algorithm.generateKeyPair().getPublic()),409);
  check(OfficialEditorEngine.rebaseTarget(before,before,after).equals(after));
  rejects(()->OfficialEditorEngine.rebaseTarget(after,before,after),403);
  Node unrelated=me.lucko.luckperms.common.node.types.Meta.builder("other","value").build();
  rejects(()->OfficialEditorEngine.validateTrustDelta(before,Set.of(ordinary,trust,unrelated),keys.getPublic()),409);
  Node contextual=me.lucko.luckperms.common.node.types.Meta.builder("lp-editor-key","contextual").withContext("server","alpha").build();
  rejects(()->OfficialEditorEngine.validateTrustDelta(Set.of(contextual),after,keys.getPublic()),409);
  check(RealtimeEditor.containsText(Component.text("nonceabc").clickEvent(net.kyori.adventure.text.event.ClickEvent.runCommand("/forbidden")),"nonceabc"));
  // Actual official serializer is used in these tests, not custom permission/node algorithms.
  Node protectedNode=NodeJsonSerializer.deserializeNode(json("{\"type\":\"permission\",\"key\":\"group._oblp_builtin_envsuperusers\",\"value\":true}"));
  TestSender sender=new TestSender();var user=new PermissionHolderIdentifier("user",sender.getUniqueId().toString());
  rejects(()->OfficialEditorEngine.checkNode(sender,user,protectedNode,true),403);
  rejects(()->OfficialEditorEngine.checkNode(sender,user,protectedNode,false),403);
  Node perm=NodeJsonSerializer.deserializeNode(json("{\"key\":\"test.node\",\"value\":true}"));
  rejects(()->OfficialEditorEngine.checkNode(sender,user,perm,true),403);check(sender.checked.equals("luckperms.user.permission.set"));
  sender.grants.add("luckperms.user.permission.set");OfficialEditorEngine.checkNode(sender,user,perm,true);check(true);
  Node temp=NodeJsonSerializer.deserializeNode(json("{\"key\":\"test.node\",\"value\":false,\"expiry\":4000000000,\"context\":{\"server\":\"alpha\"}}"));
  rejects(()->OfficialEditorEngine.checkNode(sender,user,temp,false),403);check(sender.checked.equals("luckperms.user.permission.unsettemp"));
  var group=new PermissionHolderIdentifier("group","test");
  check(OfficialEditorEngine.nodeCommand(user,perm,true)==CommandPermission.USER_PERM_SET);
  check(OfficialEditorEngine.nodeCommand(group,temp,false)==CommandPermission.GROUP_PERM_UNSET_TEMP);
  for(String wire:List.of("{\"key\":\"group.other\",\"value\":false}","{\"key\":\"group.other\",\"value\":true,\"expiry\":4000000000}","{\"key\":\"weight.10\",\"value\":false}","{\"key\":\"displayname.Test\",\"value\":true,\"expiry\":4000000000}")){Node n=NodeJsonSerializer.deserializeNode(json(wire));rejects(()->OfficialEditorEngine.checkNode(sender,group,n,true),403);rejects(()->OfficialEditorEngine.checkNode(sender,group,n,false),403);}
  Node meta=NodeJsonSerializer.deserializeNode(json("{\"key\":\"meta.test.value\",\"value\":true}"));rejects(()->OfficialEditorEngine.checkNode(sender,user,meta,true),403);
  rejects(()->OfficialEditorEngine.decodeNodes(JsonParser.parseString("[{\"key\":\"a\",\"value\":true},{\"key\":\"a\",\"value\":true}]").getAsJsonArray()),400);
  rejects(()->OfficialEditorEngine.opaque(json("{\"code\":\"../other\"}"),"code"),400);
  check(OfficialEditorEngine.opaque(json("{\"code\":\"Ab123\"}"),"code").equals("Ab123"));
  rejects(()->OfficialEditorEngine.owner(json("{\"owner\":\"00000000-0000-0000-0000-000000000000\"}")),400);
  check(me.lucko.luckperms.common.context.ImmutableContextSetImpl.of("server","alpha").contains("server","alpha"));
  rejects(()->StrictJson.parse("{\"x\":1,\"x\":2}"),400);
  rejects(()->StrictJson.parse("{\"x\":NaN}"),400);
  rejects(()->OfficialEditorEngine.decodeNodes(JsonParser.parseString("[{\"key\":\"a\",\"value\":true,\"expiry\":-1}]").getAsJsonArray()),400);
  rejects(()->OfficialEditorEngine.decodeNodes(JsonParser.parseString("[{\"key\":\"a\",\"value\":true,\"context\":{\"a\":42}}]").getAsJsonArray()),400);
  try {new BridgeServer.Config("127.0.0.1",0,"",5);throw new AssertionError();}catch(IllegalArgumentException e){check(true);}
  BridgeServer.Engine engine=new BridgeServer.Engine(){public String luckPermsVersion(){return LpProfile.VERSION;}public JsonObject create(JsonObject o){return json("{\"sessionId\":\"fixture\"}");}public JsonObject apply(JsonObject o){return json("{\"status\":\"no_changes\",\"changes\":0}");}public JsonObject trust(JsonObject o){return json("{\"sessionId\":\"fixture\",\"status\":\"trusted\"}");}public JsonObject events(JsonObject o){return json("{\"sessionId\":\"fixture\",\"currentSessionId\":\"fixture\",\"events\":[]}");}};
  try(BridgeServer server=new BridgeServer(engine,new BridgeServer.Config("127.0.0.1",0,"isolated-test-key",5))) {
   server.start();check(server.authenticated("Bearer isolated-test-key"));check(!server.authenticated("Bearer wrong"));check(!server.authenticated(null));
   HttpClient client=HttpClient.newHttpClient();String base="http://127.0.0.1:"+server.port();
   check(send(client,base,"/health","GET",null,null).statusCode()==401);
   var health=send(client,base,"/health","GET","Bearer isolated-test-key",null);check(health.statusCode()==200);check(json(health.body()).get("healthy").getAsBoolean());check(json(health.body()).get("version").getAsString().equals("2"));check(json(health.body()).get("mode").getAsString().equals("trust_realtime"));check(json(health.body()).get("luckPermsVersion").getAsString().equals(LpProfile.VERSION));check(json(health.body()).get("profile").getAsString().equals(LpProfile.ID));
   check(send(client,base,"/v1/editor/trust","POST","Bearer isolated-test-key","{}").statusCode()==200);
   check(send(client,base,"/v1/editor/events","POST","Bearer isolated-test-key","{}").statusCode()==200);
   check(send(client,base,"/v1/editor/trust","GET","Bearer isolated-test-key",null).statusCode()==405);
   check(send(client,base,"/v1/editor/events","POST",null,"{}").statusCode()==401);
   check(send(client,base,"/v1/editor/apply","GET","Bearer isolated-test-key",null).statusCode()==405);
   check(send(client,base,"/v1/editor/apply","POST","Bearer isolated-test-key","{}").statusCode()==200);
   check(send(client,base,"/v1/editor/sessions","POST","Bearer isolated-test-key","{}").statusCode()==200);
   check(send(client,base,"/not-found","POST","Bearer isolated-test-key","{}").statusCode()==404);
   check(send(client,base,"/v1/editor/apply?x=1","POST","Bearer isolated-test-key","{}").statusCode()==400);
   check(send(client,base,"/v1/editor/apply","POST","Bearer isolated-test-key","not json").statusCode()==400);
   check(send(client,base,"/v1/editor/apply","POST","Bearer isolated-test-key","x".repeat(1048577)).statusCode()==413);
  }
  BridgeServer.Engine faults=new BridgeServer.Engine(){
   public JsonObject create(JsonObject body){throw new BridgeError(403,"argument_permission_denied","SECRET nonce key");}
   public JsonObject apply(JsonObject body){BridgeError.writing();BridgeError.verifying();throw new BridgeError(409,"snapshot_conflict","SECRET payload");}
   public JsonObject trust(JsonObject body){if(body.has("after")){BridgeError.writing();BridgeError.verifying();}throw new BridgeError(409,"snapshot_conflict","SECRET nonce");}
  };
  try(BridgeServer server=new BridgeServer(faults,new BridgeServer.Config("127.0.0.1",0,"local-test-key",5))){
   server.start();HttpClient client=HttpClient.newHttpClient();String base="http://127.0.0.1:"+server.port();
   for(String path:List.of("sessions","apply","trust")){
    var response=send(client,base,"/v1/editor/"+path,"POST","Bearer local-test-key","{}");JsonObject result=json(response.body());
    check(!response.body().contains("SECRET")&&!result.getAsJsonObject("error").has("message"));
    check(result.get("outcome").getAsString().equals(path.equals("apply")?"unknown":"rejected"));
    check(result.get("writeAttempted").getAsBoolean()==path.equals("apply"));
   }
   JsonObject afterRequest=new JsonObject();afterRequest.addProperty("after",true);
   var response=send(client,base,"/v1/editor/trust","POST","Bearer local-test-key",afterRequest.toString());JsonObject result=json(response.body());
   check(result.get("outcome").getAsString().equals("unknown")&&result.get("writeAttempted").getAsBoolean());
   check(result.getAsJsonObject("error").get("phase").getAsString().equals("verify"));
  }
  System.out.println("PASS "+checks+" isolated HTTP/official-node/permission checks");
 }
 static HttpResponse<String> send(HttpClient c,String base,String path,String method,String auth,String body)throws Exception {var b=HttpRequest.newBuilder(URI.create(base+path));if(auth!=null)b.header("Authorization",auth);if(body!=null)b.header("Content-Type","application/json");b.method(method,body==null?HttpRequest.BodyPublishers.noBody():HttpRequest.BodyPublishers.ofString(body));return c.send(b.build(),HttpResponse.BodyHandlers.ofString());}
}
