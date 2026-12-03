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
 static class TestSender implements Sender {
  Set<String> grants=new HashSet<>();String checked;
  public LuckPermsPlugin getPlugin(){return null;}public String getName(){return "test";}public UUID getUniqueId(){return UUID.fromString("12345678-1234-1234-1234-123456789012");}
  public void sendMessage(Component c){}public Tristate getPermissionValue(String p){checked=p;return grants.contains(p)?Tristate.TRUE:Tristate.FALSE;}public boolean hasPermission(String p){return getPermissionValue(p)==Tristate.TRUE;}public boolean hasPermission(CommandPermission p){return hasPermission(p.getPermission());}public void performCommand(String c){throw new UnsupportedOperationException();}public boolean isConsole(){return false;}
 }
 public static void main(String[] args)throws Exception {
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
  BridgeServer.Engine engine=new BridgeServer.Engine(){public JsonObject create(JsonObject o){return json("{\"sessionId\":\"fixture\"}");}public JsonObject apply(JsonObject o){return json("{\"status\":\"no_changes\",\"changes\":0}");}};
  try(BridgeServer server=new BridgeServer(engine,new BridgeServer.Config("127.0.0.1",0,"isolated-test-key",5))) {
   server.start();check(server.authenticated("Bearer isolated-test-key"));check(!server.authenticated("Bearer wrong"));check(!server.authenticated(null));
   HttpClient client=HttpClient.newHttpClient();String base="http://127.0.0.1:"+server.port();
   check(send(client,base,"/health","GET",null,null).statusCode()==401);
   var health=send(client,base,"/health","GET","Bearer isolated-test-key",null);check(health.statusCode()==200);check(json(health.body()).get("healthy").getAsBoolean());
   check(send(client,base,"/v1/editor/apply","GET","Bearer isolated-test-key",null).statusCode()==405);
   check(send(client,base,"/v1/editor/apply","POST","Bearer isolated-test-key","{}").statusCode()==200);
   check(send(client,base,"/v1/editor/sessions","POST","Bearer isolated-test-key","{}").statusCode()==200);
   check(send(client,base,"/not-found","POST","Bearer isolated-test-key","{}").statusCode()==404);
   check(send(client,base,"/v1/editor/apply?x=1","POST","Bearer isolated-test-key","{}").statusCode()==400);
   check(send(client,base,"/v1/editor/apply","POST","Bearer isolated-test-key","not json").statusCode()==400);
   check(send(client,base,"/v1/editor/apply","POST","Bearer isolated-test-key","x".repeat(1048577)).statusCode()==413);
  }
  System.out.println("PASS "+checks+" isolated HTTP/official-node/permission checks");
 }
 static HttpResponse<String> send(HttpClient c,String base,String path,String method,String auth,String body)throws Exception {var b=HttpRequest.newBuilder(URI.create(base+path));if(auth!=null)b.header("Authorization",auth);if(body!=null)b.header("Content-Type","application/json");b.method(method,body==null?HttpRequest.BodyPublishers.noBody():HttpRequest.BodyPublishers.ofString(body));return c.send(b.build(),HttpResponse.BodyHandlers.ofString());}
}
