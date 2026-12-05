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
 // ---- bytebin 429 contract: shared cooldown, bounded retry, real HTTP 429 plus header ----
 // Real remapped okhttp Response; only the two members the engine reads are populated.
 static me.lucko.luckperms.common.http.UnsuccessfulRequestException official(int code,String retryAfter){
  me.lucko.luckperms.lib.okhttp3.Response.Builder builder=new me.lucko.luckperms.lib.okhttp3.Response.Builder()
    .request(new me.lucko.luckperms.lib.okhttp3.Request.Builder().url("https://bytebin.invalid/post").build())
    .protocol(me.lucko.luckperms.lib.okhttp3.Protocol.HTTP_1_1).code(code).message("status");
  if(retryAfter!=null)builder.header("Retry-After",retryAfter);
  return new me.lucko.luckperms.common.http.UnsuccessfulRequestException(builder.build());
 }
 static void rateLimitChecks(){
  // Monotonic nanos only: the injected clock is immune to any wall-clock jump.
  long[] now={1_000_000_000_000L};RateLimit clock=new RateLimit(()->now[0]);
  check(clock.seconds("120")==120);check(clock.seconds(" 45 ")==45);
  long wall=System.currentTimeMillis();
  String date=java.time.format.DateTimeFormatter.RFC_1123_DATE_TIME.format(java.time.ZonedDateTime.ofInstant(java.time.Instant.ofEpochMilli(wall+90_000),java.time.ZoneOffset.UTC));
  check(clock.seconds(date)==90);
  // A date is measured from "now", so sub-second remainder is rounded up, never down.
  String edge=java.time.format.DateTimeFormatter.RFC_1123_DATE_TIME.format(java.time.ZonedDateTime.ofInstant(java.time.Instant.ofEpochMilli(wall+2_400),java.time.ZoneOffset.UTC));
  check(RateLimit.parse(edge)>=2);
  String past=java.time.format.DateTimeFormatter.RFC_1123_DATE_TIME.format(java.time.ZonedDateTime.ofInstant(java.time.Instant.ofEpochMilli(wall-90_000),java.time.ZoneOffset.UTC));
  check(clock.seconds(past)==0);
  for(String unusable:Arrays.asList(null,"","   ","abc","-5","1.5","Wed, 21 Oct 2015 07:28:00","x".repeat(129))){check(clock.seconds(unusable)==RateLimit.FALLBACK_SECONDS);}
  // A huge but well-formed delta saturates instead of degrading to the shorter fallback.
  check(RateLimit.parse("9".repeat(30))==RateLimit.MAX_SECONDS);
  check(RateLimit.parse("999999999999")==RateLimit.MAX_SECONDS);
  // Leading zeros are stripped before range checking: this is 0, not a saturated 68 years.
  check(RateLimit.parse("00000000000")==0L);
  check(RateLimit.parse("0000000000000000000000000000005")==5L);
  check(clock.seconds("00000000000")==0L);
  check(clock.seconds("9".repeat(30))==RateLimit.MAX_SECONDS);
  check(RateLimit.waitMillis(null,1)==RateLimit.BACKOFF_MILLIS);check(RateLimit.waitMillis(null,2)==2*RateLimit.BACKOFF_MILLIS);
  check(RateLimit.waitMillis(null,9)==RateLimit.BACKOFF_CAP_MILLIS);check(RateLimit.waitMillis("30",1)==30_000);check(RateLimit.waitMillis("0",1)==0);
  check(RateLimit.waitMillis("9".repeat(30),1)==RateLimit.MAX_SECONDS*1000);check(RateLimit.waitMillis(null,1,RateLimit.MAX_SECONDS)==RateLimit.MAX_SECONDS*1000);
  clock.cooldown(60);clock.cooldown(600);check(clock.remainingSeconds()==600);clock.cooldown(5);check(clock.remainingSeconds()==600);
  now[0]+=599_000_000_000L;check(clock.remainingSeconds()==1);
  try{clock.check();throw new AssertionError("active cooldown must refuse");}catch(RateLimit.Limited limited){check(limited.seconds==1);}
  now[0]+=1_000_000_000L;clock.check();check(clock.remainingSeconds()==0);
  // Saturating arithmetic: an extreme cooldown must not wrap into an expired one.
  clock.cooldown(Long.MAX_VALUE);check(clock.remainingSeconds()==RateLimit.MAX_SECONDS);
  clock.cooldown(0);check(clock.remainingSeconds()==RateLimit.MAX_SECONDS);
  check(OfficialEditorEngine.officialLimited(official(429,"30")));check(!OfficialEditorEngine.officialLimited(official(503,null)));
  check(!OfficialEditorEngine.officialLimited(official(403,"30")));
  // Real okhttp trims header values, so " 30 " is read back as "30".
  check(OfficialEditorEngine.officialRetryAfter(official(429," 30 ")).equals("30"));
  check(OfficialEditorEngine.officialRetryAfter(official(429,null))==null);
  check(RateLimit.await(0));check(!RateLimit.await(-1));
  RateLimit.enter(1_500L);
  try{check(RateLimit.await(1_000L));check(!RateLimit.await(120_000L));check(RateLimit.remaining()>0);}finally{RateLimit.exit();}
  BridgeError refused=RateLimit.refused(42);
  check(refused.http==429&&refused.code.equals("rate_limited")&&refused.retryAfterSeconds==42);
  check(!refused.classified("apply").writeAttempted&&refused.classified("apply").phase.equals("apply"));
  check(!BridgeError.fault("bytebin_unavailable","apply").has("retryAfterSeconds"));
  check(BridgeError.fault("rate_limited","apply",60L).get("retryAfterSeconds").getAsLong()==60);
  check(BridgeError.reason(refused,"followup").get("retryAfterSeconds").getAsLong()==42);
  check(BridgeError.reason(refused,"verify").get("code").getAsString().equals("rate_limited"));
  check(BridgeError.reason(official(429,"30"),"verify").get("code").getAsString().equals("internal_failure"));
  // The wire never carries an out-of-range cooldown.
  check(RateLimit.refused(Long.MAX_VALUE).retryAfterSeconds<=Integer.MAX_VALUE);
 }
 static void rateLimitHttpChecks()throws Exception {
  BridgeServer.Engine engine=new BridgeServer.Engine(){
   public JsonObject create(JsonObject body){throw RateLimit.refused(120);}
   public JsonObject apply(JsonObject body){BridgeError.writing();BridgeError.verifying();throw RateLimit.refused(30);}
  };
  try(BridgeServer server=new BridgeServer(engine,new BridgeServer.Config("127.0.0.1",0,"rate-test-key",5))){
   server.start();HttpClient client=HttpClient.newHttpClient();String base="http://127.0.0.1:"+server.port();
   var create=send(client,base,"/v1/editor/sessions","POST","Bearer rate-test-key","{}");
   check(create.statusCode()==429);check("120".equals(create.headers().firstValue("Retry-After").orElse(null)));
   JsonObject body=json(create.body());
   check(body.getAsJsonObject("error").get("code").getAsString().equals("rate_limited"));
   check(body.getAsJsonObject("error").get("retryAfterSeconds").getAsLong()==120);
   check(body.get("outcome").getAsString().equals("rejected")&&!body.get("writeAttempted").getAsBoolean());
   check(!create.body().contains("bytebin.invalid"));
   var apply=send(client,base,"/v1/editor/apply","POST","Bearer rate-test-key","{}");
   check(apply.statusCode()==429);
   JsonObject applied=json(apply.body());
   check(applied.get("outcome").getAsString().equals("unknown")&&applied.get("writeAttempted").getAsBoolean());
  }
 }
 /**
  * Exercises the REAL production retry core (OfficialEditorEngine.publicRetry) with a
  * Callable that throws real remapped okhttp 429s. Deleting the production retry, or
  * changing its cap/wait policy, must fail these assertions.
  */
 static void retryPolicyChecks()throws Exception {
  RateLimit noWait=new RateLimit(()->0L);
  // Success after two 429s, header "0" so no real sleeping occurs.
  int[] calls={0};
  String ok=OfficialEditorEngine.publicRetry(()->{
   if(++calls[0]<=2)throw official(429,"0");
   return "done";
  },noWait);
  check(ok.equals("done")&&calls[0]==3);
  check(noWait.remainingSeconds()==0);
  // All four attempts 429: stops at the cap and publishes a cooldown.
  int[] exhausted={0};
  try{
   OfficialEditorEngine.publicRetry(()->{exhausted[0]++;throw official(429,"0");},new RateLimit(()->0L));
   throw new AssertionError("exhaustion must throw");
  }catch(BridgeError rateLimited){
   check(rateLimited.http==429&&rateLimited.code.equals("rate_limited"));
   check(exhausted[0]==RateLimit.ATTEMPTS&&exhausted[0]==4);
   // Header "0" is a usable zero delay, so the published cooldown is 0, not the fallback.
   check(rateLimited.retryAfterSeconds!=null&&rateLimited.retryAfterSeconds==0L);
  }
  // A non-429 status is terminal on the very first attempt, and is not rate_limited.
  int[] once={0};
  try{
   OfficialEditorEngine.publicRetry(()->{once[0]++;throw official(503,"0");},new RateLimit(()->0L));
   throw new AssertionError("503 must throw");
  }catch(BridgeError unavailable){
   check(unavailable.http==503&&unavailable.code.equals("bytebin_unavailable"));
   check(once[0]==1);
  }
  // A Retry-After beyond the observation budget ends the call after ONE attempt.
  int[] longWait={0};RateLimit longClock=new RateLimit(()->0L);
  RateLimit.enter(1_000L);
  try{
   OfficialEditorEngine.publicRetry(()->{longWait[0]++;throw official(429,"10");},longClock);
   throw new AssertionError("over-budget wait must throw");
  }catch(BridgeError budget){
   check(longWait[0]==1);
   check(budget.retryAfterSeconds==10L);
  }finally{RateLimit.exit();}
  // A usable header is honoured exactly as the shared cooldown (budget forces a fast give-up).
  RateLimit header=new RateLimit(()->0L);
  RateLimit.enter(1_000L);
  try{
   try{OfficialEditorEngine.publicRetry(()->{throw official(429,"7");},header);throw new AssertionError();}
   catch(BridgeError limited){check(limited.retryAfterSeconds==7L);}
  }finally{RateLimit.exit();}
  check(header.remainingSeconds()==7);
  // A 429 carrying no usable delay ends with the conservative local fallback.
  RateLimit missing=new RateLimit(()->0L);
  RateLimit.enter(1_000L);
  try{
   try{OfficialEditorEngine.publicRetry(()->{throw official(429,null);},missing);throw new AssertionError();}
   catch(BridgeError limited){check(limited.retryAfterSeconds==RateLimit.FALLBACK_SECONDS);}
  }finally{RateLimit.exit();}
  check(missing.remainingSeconds()==RateLimit.FALLBACK_SECONDS);
  // An already-published cooldown is consumed instead of re-spending the same header.
  RateLimit reused=new RateLimit(()->0L);
  reused.cooldown(5);
  check(RateLimit.waitMillis("60",1,reused.remainingSeconds())==5_000L);
  check(RateLimit.waitMillis("60",1,0)==60_000L);
   check(RateLimit.remaining()==0);
   int[] socketCalls={0};
   try{
    OfficialEditorEngine.publicRetry(()->{socketCalls[0]++;throw official(429,"3600");},new RateLimit(()->0L));
    throw new AssertionError("unbudgeted wait must refuse");
   }catch(BridgeError limited){check(socketCalls[0]==1&&limited.retryAfterSeconds==3600L);}

 }
 public static void main(String[] args)throws Exception {
  rateLimitChecks();rateLimitHttpChecks();retryPolicyChecks();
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
