package org.oblp.editorbridge;

import com.google.gson.*;
import net.luckperms.api.LuckPerms;
import net.luckperms.api.context.ImmutableContextSet;
import net.luckperms.api.query.QueryOptions;
import net.luckperms.api.node.Node;
import net.luckperms.api.node.types.*;
import net.luckperms.api.util.Tristate;
import net.kyori.adventure.text.Component;
import me.lucko.luckperms.common.api.implementation.ApiUser;
import me.lucko.luckperms.common.model.*;
import me.lucko.luckperms.common.plugin.LuckPermsPlugin;
import me.lucko.luckperms.common.sender.Sender;
import me.lucko.luckperms.common.command.access.*;
import me.lucko.luckperms.common.node.utils.NodeJsonSerializer;
import me.lucko.luckperms.common.http.AbstractHttpClient;
import me.lucko.luckperms.common.webeditor.*;
import java.time.Instant;
import java.util.*;
import java.util.concurrent.*;

final class OfficialEditorEngine implements BridgeServer.Engine {
    static final String RESERVED="_oblp_builtin_envsuperusers";
    private final LuckPerms api;
    private volatile LuckPermsPlugin plugin;
    private final Map<String,Session> sessions=new ConcurrentHashMap<>();
    private final Object applyLock=new Object();
    private final Object lifecycleGate=new Object();
    /** One deadline shared by every public bytebin entry point of this engine. */
    private final RateLimit publicCooldown;
    private final int cap=256;

    private volatile boolean closed;
    private final java.util.concurrent.atomic.AtomicBoolean closing=new java.util.concurrent.atomic.AtomicBoolean();
    private final ScheduledExecutorService expiry=Executors.newSingleThreadScheduledExecutor(r->{Thread t=new Thread(r,"oblp-editor-expiry");t.setDaemon(true);return t;});
    private record Binding(UUID owner,String bot) {}
    private final Map<Binding,Session> currentSessions=new HashMap<>();
    private static final class Session {
        final UUID owner;final String bot;final ImmutableContextSet contexts;final JsonObject scope;final long expires;
        final Map<PermissionHolderIdentifier,Set<Node>> wireBaseline,baseline;
        final Deque<JsonObject> events=new ArrayDeque<>();
        JsonObject result;
        String code,status="ready",currentCode;long generation;boolean rebased;
        RealtimeEditor realtime;Session successor;
        Session(UUID owner,String bot,ImmutableContextSet contexts,JsonObject scope,Map<PermissionHolderIdentifier,Set<Node>> baseline) {this.owner=owner;this.bot=bot;this.contexts=contexts;this.scope=scope.deepCopy();this.wireBaseline=new LinkedHashMap<>(baseline);this.baseline=new LinkedHashMap<>(baseline);expires=Instant.now().getEpochSecond()+900;}
        Binding binding(){return new Binding(owner,bot);}
    }
    OfficialEditorEngine(LuckPerms api) {this(api,new RateLimit(RateLimit.SYSTEM));}
    OfficialEditorEngine(LuckPerms api,RateLimit publicCooldown) {this.api=api;this.publicCooldown=publicCooldown;expiry.scheduleWithFixedDelay(()->{synchronized(applyLock){long now=Instant.now().getEpochSecond();for(Session s:sessions.values())if(s.expires<now&&!s.status.equals("applying")){if(currentSessions.get(s.binding())==s&&s.realtime!=null)s.realtime.close();currentSessions.remove(s.binding(),s);sessions.remove(s.code,s);}}},15,15,TimeUnit.SECONDS);}
    /** Refuses the next public call while the shared cooldown holds; never sleeps under a lock. */
    private void publicGate(){try{publicCooldown.check();}catch(RateLimit.Limited limited){throw RateLimit.refused(limited.seconds);}}

    /**
     * The ONE bounded 429 retry implementation, shared by production and tests.
     * Retries only a real official 429 of this single request; the surrounding operation
     * is never re-run, and every wait is bounded by the remaining observation budget.
     */
    static <T>T publicRetry(java.util.concurrent.Callable<T> request,RateLimit cooldown){
        for(int attempt=1;;attempt++){
            try{
                return request.call();
            }catch(me.lucko.luckperms.common.http.UnsuccessfulRequestException failed){
                if(!officialLimited(failed))throw new BridgeError(503,"bytebin_unavailable","Official bytebin request was rejected");
                String header=officialRetryAfter(failed);
                Long delay=RateLimit.parse(header);
                if(delay!=null)cooldown.cooldown(delay);
                if(attempt<RateLimit.ATTEMPTS&&RateLimit.await(RateLimit.waitMillis(header,attempt,cooldown.remainingSeconds())))continue;
                // Give up: only now publish the conservative local fallback for a missing delay.
                long seconds=delay!=null?delay:RateLimit.FALLBACK_SECONDS;
                cooldown.cooldown(seconds);
                throw RateLimit.refused(Math.max(seconds,cooldown.remainingSeconds()));
            }catch(RateLimit.Limited limited){
                throw RateLimit.refused(limited.seconds);
            }catch(BridgeError controlled){
                throw controlled;
            }catch(RuntimeException|LinkageError unexpected){
                throw unexpected;
            }catch(Exception other){
                throw new BridgeError(503,"bytebin_unavailable","Official bytebin request failed");
            }
        }
    }
    /** Production entry for every official bytebin call: gate a new operation, then retry. */
    private <T>T publicCall(java.util.concurrent.Callable<T> request){
        publicGate();
        return publicRetry(request,publicCooldown);
    }
    /** Real official status and Retry-After header; never the exception's own text. */
    static String officialRetryAfter(me.lucko.luckperms.common.http.UnsuccessfulRequestException failure){
        try{
            var response=failure.getResponse();
            return response==null?null:response.header("Retry-After");
        }catch(RuntimeException|LinkageError unavailable){BridgeError.diagnostic("unavailable","bytebin");return null;}
    }
    static boolean officialLimited(me.lucko.luckperms.common.http.UnsuccessfulRequestException failure){
        try{
            var response=failure.getResponse();
            return response!=null&&response.code()==429;
        }catch(RuntimeException|LinkageError unavailable){BridgeError.diagnostic("unavailable","bytebin");return false;}
    }
    private boolean valid(Session s){return !closed&&s.expires>=Instant.now().getEpochSecond()&&currentSessions.get(s.binding())==s&&s.status.equals("ready");}
    private void event(Session s,String type,String nonce,String browser,String newCode,int changes){JsonObject e=new JsonObject();e.addProperty("type",type);if(nonce!=null)e.addProperty("nonce",nonce);if(browser!=null)e.addProperty("browser",RealtimeEditor.cleanBrowser(browser));if(newCode!=null)e.addProperty("newSessionId",newCode);if(changes>=0)e.addProperty("changes",changes);e.addProperty("expiresAt",s.successor==null?s.expires:s.successor.expires);if((type.equals("partial")||type.equals("unknown"))&&s.result!=null&&s.result.has("fault"))e.add("fault",s.result.get("fault").deepCopy());
        if(type.equals("followup_failed")&&s.result!=null&&s.result.has("secondary")){JsonArray reasons=new JsonArray();for(var reason:s.result.getAsJsonArray("secondary"))if(reason.getAsJsonObject().get("phase").getAsString().equals("followup"))reasons.add(reason.deepCopy());e.add("secondary",reasons);}
        if(s.events.size()==64)s.events.removeFirst();s.events.addLast(e);}
    private Session bound(JsonObject body,boolean needCurrent){if(closed)throw new BridgeError(503,"engine_closed","Bridge closed");String id=opaque(body,"sessionId");Session s=sessions.get(id);if(s==null)throw new BridgeError(404,"unknown_session","Unknown bridge session");if(!s.owner.equals(owner(body))||!s.bot.equals(string(body,"botId")))throw new BridgeError(403,"session_identity_mismatch","Session identity mismatch");if(s.expires<Instant.now().getEpochSecond())throw new BridgeError(410,"session_expired","Session expired");if(needCurrent&&!valid(s))throw new BridgeError(409,"session_not_ready","Stale generation or uncertain outcome");return s;}
    @Override public void close(){
        if(!closing.compareAndSet(false,true))return;
        synchronized(lifecycleGate){closed=true;
            // This gate only protects admission/publication, never an official write or applyLock.
            for(Session s:sessions.values())if(s.realtime!=null)s.realtime.stopAdmission();
        }
        expiry.shutdownNow();
        long deadline=System.nanoTime()+TimeUnit.SECONDS.toNanos(1);
        if(!Thread.holdsLock(applyLock))for(Session s:sessions.values())if(s.realtime!=null){long left=deadline-System.nanoTime();if(left<=0)break;s.realtime.awaitClosed(Math.max(1,TimeUnit.NANOSECONDS.toMillis(left)));}
        BridgeServer.awaitExecutor(expiry,Math.max(0,TimeUnit.NANOSECONDS.toMillis(deadline-System.nanoTime())));
    }
    @Override public JsonObject events(JsonObject body){ready();fields(body,"sessionId","owner","botId","contexts");synchronized(applyLock){Session s=bound(body,false);require(sender(s.owner,contexts(body)),"luckperms.editor");Session current=currentSessions.get(s.binding());if(current!=s&&s.successor!=current)throw new BridgeError(409,"stale_generation","Session replaced");JsonArray events=new JsonArray();while(!s.events.isEmpty())events.add(s.events.removeFirst());JsonObject out=new JsonObject();out.addProperty("sessionId",s.code);out.add("events",events);out.addProperty("currentSessionId",current==null?s.currentCode:current.code);out.addProperty("expiresAt",current==null?s.expires:current.expires);return out;}}
    @Override public JsonObject trust(JsonObject body){ready();fields(body,"sessionId","nonce","owner","botId","contexts");String nonce=trustNonce(body);synchronized(applyLock){Session s=bound(body,true);DelegatedSender fresh=sender(s.owner,contexts(body));require(fresh,"luckperms.trusteditor");if(s.realtime==null||s.realtime.isClosed())throw new BridgeError(409,"socket_unavailable","Realtime socket unavailable");var key=s.realtime.attempted(nonce);if(key==null)throw new BridgeError(403,"invalid_nonce","No current attempted connection");List<String> warnings=new ArrayList<>();for(var e:s.baseline.entrySet())try{if(!nodes(load(e.getKey())).equals(e.getValue()))warnings.add(e.getKey().getType()+":"+e.getKey().getName());}catch(RuntimeException|LinkageError drift){warnings.add(e.getKey().getType()+":"+e.getKey().getName());}var ownerId=new PermissionHolderIdentifier("user",s.owner.toString());Set<Node> before=nodes(load(ownerId));try{BridgeError.writing();if(!s.realtime.trust(nonce)){BridgeError.verifying();throw new BridgeError(403,"trust_rejected","Official trust rejected");}BridgeError.verifying();Set<Node> after=nodes(load(ownerId));fresh.refresh();if(!plugin.getWebEditorStore().keystore().isTrusted(fresh,key.getEncoded()))throw new BridgeError(503,"trust_readback_failed","Official key not persisted");validateTrustDelta(before,after,key);for(var e:s.baseline.entrySet())if(!e.getKey().equals(ownerId))try{if(!nodes(load(e.getKey())).equals(e.getValue()))warnings.add(e.getKey().getType()+":"+e.getKey().getName());}catch(RuntimeException|LinkageError drift){warnings.add(e.getKey().getType()+":"+e.getKey().getName());}if(s.baseline.containsKey(ownerId)){s.baseline.put(ownerId,after);s.rebased=true;}JsonObject out=new JsonObject();out.addProperty("sessionId",s.code);out.addProperty("status","trusted");out.addProperty("outcome","completed");out.addProperty("writeAttempted",true);if(!warnings.isEmpty()){JsonArray a=new JsonArray();for(String w:warnings)a.add(w);out.add("warnings",a);}return out;}catch(RuntimeException|LinkageError e){s.status="unknown";try{s.realtime.close();}catch(RuntimeException|LinkageError cleanup){BridgeError.diagnostic("internal","cleanup");}BridgeError.verifying();if(e instanceof BridgeError b)throw b.classified("trust");throw new BridgeError(503,e instanceof LinkageError?"internal_version_incompatible":"internal_failure","Trust observation failed").classified("trust");}}}
    static boolean trustMeta(Node n){return n instanceof MetaNode m&&m.getMetaKey().equals("lp-editor-key")&&n.getContexts().isEmpty()&&!n.hasExpiry()&&n.getValue();}
    static Set<Node> withoutTrust(Set<Node> nodes){Set<Node> out=new HashSet<>(nodes);out.removeIf(OfficialEditorEngine::trustMeta);return out;}
    static void validateTrustDelta(Set<Node> before,Set<Node> after,java.security.PublicKey key){try{String hash=Base64.getEncoder().encodeToString(java.security.MessageDigest.getInstance("SHA-1").digest(key.getEncoded()));Set<Node> exact=Set.of(me.lucko.luckperms.common.node.types.Meta.builder("lp-editor-key",hash).build());Set<Node> actual=new HashSet<>(after);actual.removeIf(n->!trustMeta(n));if(!withoutTrust(before).equals(withoutTrust(after))||!actual.equals(exact))throw new BridgeError(409,"trust_side_effect_conflict","Unexpected trust metadata or unrelated mutation");}catch(java.security.NoSuchAlgorithmException e){throw new IllegalStateException(e);}}
    static Set<Node> rebaseTarget(Set<Node> target,Set<Node> wire,Set<Node> effective){Set<Node> tw=new HashSet<>(target),ww=new HashSet<>(wire);tw.removeIf(n->!trustMeta(n));ww.removeIf(n->!trustMeta(n));if(!tw.equals(ww))throw new BridgeError(403,"trust_meta_tampered","Proposal modified trusted metadata");Set<Node> out=new HashSet<>(target);out.removeIf(OfficialEditorEngine::trustMeta);for(Node n:effective)if(trustMeta(n))out.add(n);return Set.copyOf(out);}

    private synchronized void ready() {if(closed)throw new BridgeError(503,"engine_closed","Bridge closed");if(plugin!=null)return;var group=await(api.getGroupManager().loadGroup("default")).orElseThrow(()->new BridgeError(503,"backend_not_ready","Official initial storage is not ready; existing default group required"));plugin=me.lucko.luckperms.common.api.implementation.ApiGroup.cast(group).getPlugin();registerContextCalculator();}
    private boolean contextCalculatorRegistered;
    /** Key to values the caller reported; offered as picker candidates. */
    private final Map<String,Set<String>> contextHints=new java.util.concurrent.ConcurrentHashMap<>();
    void contextHints(com.google.gson.JsonElement value) {
        if(!value.isJsonObject())throw BridgeError.bad("contextHints must be an object");
        Map<String,Set<String>> parsed=new LinkedHashMap<>();
        int total=0;
        for(var entry:value.getAsJsonObject().entrySet()){
            String key=entry.getKey();
            if(!key.matches("[A-Za-z0-9_-]{1,32}"))throw BridgeError.bad("Invalid context hint key");
            if(!entry.getValue().isJsonArray())throw BridgeError.bad("context hint values must be arrays");
            Set<String> values=new LinkedHashSet<>();
            for(var item:entry.getValue().getAsJsonArray()){
                if(!item.isJsonPrimitive()||!item.getAsJsonPrimitive().isString())throw BridgeError.bad("context hint values must be strings");
                String text=item.getAsString();
                if(text.isEmpty()||text.length()>128||text.chars().anyMatch(c->c<32||c==127))throw BridgeError.bad("Invalid context hint value");
                if(++total>500)throw BridgeError.bad("Too many context hints");
                values.add(text);
            }
            if(!values.isEmpty())parsed.put(key,values);
        }
        contextHints.clear();contextHints.putAll(parsed);
    }
    /**
     * Teach the official ContextManager the keys this bridge supplies.
     *
     * The page's context picker is built from {@code getPotentialContexts()}, which
     * only knows calculators the platform registered. Ours are resolved in Python,
     * so without this the picker is empty and every context has to be typed from
     * memory. Every key the bridge sends is offered here: whoever can open the
     * editor can already read every group, user and node through it, so naming a
     * room or account in the picker reveals nothing they could not already see.
     */
    @SuppressWarnings({"unchecked","rawtypes"})
    void registerContextCalculator() {
        if(contextCalculatorRegistered)return;
        try{
            var calculator=new net.luckperms.api.context.ContextCalculator<Object>(){
                @Override public void calculate(Object subject,net.luckperms.api.context.ContextConsumer consumer){
                    // No contribution: these keys arrive with each request, and
                    // estimating a value here would invent context for a subject.
                }
                @Override public net.luckperms.api.context.ContextSet estimatePotentialContexts(){
                    var builder=net.luckperms.api.context.ImmutableContextSet.builder();
                    builder.add("platform","onebot_v11");
                    builder.add("role","member");
                    builder.add("role","admin");
                    builder.add("role","owner");
                    for(var entry:contextHints.entrySet()){
                        for(String value:entry.getValue())builder.add(entry.getKey(),value);
                    }
                    return builder.build();
                }
            };
            ((me.lucko.luckperms.common.context.manager.ContextManager)plugin.getContextManager()).registerCalculator(calculator);
            contextCalculatorRegistered=true;
        }catch(RuntimeException|LinkageError unavailable){
            BridgeError.diagnostic("internal","context_calculator");
        }
    }    @Override public String luckPermsVersion() {return api.getPluginMetadata().getVersion();}
    @Override public String profile() {return LpProfile.ID;}
    @Override public boolean healthy() {try{
        if(!api.runHealthCheck().isHealthy())return false;
        ready();return true;
    }catch(RuntimeException e){return false;}catch(LinkageError e){BridgeError.diagnostic("compatibility","health");return false;}}
    static String string(JsonObject o,String key) {if(!o.has(key)||!o.get(key).isJsonPrimitive()||!o.get(key).getAsJsonPrimitive().isString()) throw BridgeError.bad("String field required: "+key);String s=o.get(key).getAsString();if(s.isBlank()||s.length()>256) throw BridgeError.bad("Invalid string: "+key);return s;}
    static void fields(JsonObject o,String... allowed) {Set<String> a=Set.of(allowed);for(String k:o.keySet())if(!a.contains(k))throw BridgeError.bad("Unknown field: "+k);}
    static String opaque(JsonObject o,String key) {String s=string(o,key);if(!s.matches("[A-Za-z0-9]{1,128}"))throw BridgeError.bad("Invalid opaque code");return s;}
    // Official editor worker.js uses randomString(4)-randomString(4). Never reuse session-code grammar.
    static String trustNonce(JsonObject o){String nonce=string(o,"nonce");if(!nonce.matches("[0-9a-f]{4}-[0-9a-f]{4}"))throw new BridgeError(400,"invalid_nonce_format","Official nonce format required");return nonce;}
    static UUID owner(JsonObject o) {try {UUID id=UUID.fromString(string(o,"owner"));if(!id.toString().equalsIgnoreCase(string(o,"owner"))||id.equals(Sender.CONSOLE_UUID))throw BridgeError.bad("Canonical non-console owner UUID required");return id;}catch(IllegalArgumentException e){throw BridgeError.bad("Invalid owner UUID");}}
    static ImmutableContextSet contexts(JsonObject o) {if(!o.has("contexts")||!o.get("contexts").isJsonArray())throw BridgeError.bad("contexts array required");JsonArray a=o.getAsJsonArray("contexts");if(a.size()>64)throw BridgeError.bad("Too many contexts");var b=ImmutableContextSet.builder();for(var e:a){if(!e.isJsonObject())throw BridgeError.bad("Context entry must be object");var c=e.getAsJsonObject();fields(c,"key","value");b.add(string(c,"key"),string(c,"value"));}return b.build();}
    private DelegatedSender sender(UUID id,ImmutableContextSet contexts) {return new DelegatedSender(id,contexts);}
    private static void require(Sender s,String permission) {if(!s.hasPermission(permission))throw new BridgeError(403,"permission_denied","Official permission denied: "+permission);}
    private <T>T await(CompletableFuture<T> f) {try{return f.get(30,TimeUnit.SECONDS);}catch(InterruptedException e){Thread.currentThread().interrupt();throw new BridgeError(503,"backend_unavailable","Official storage interrupted; outcome unconfirmed");}catch(ExecutionException|TimeoutException e){throw new BridgeError(503,"backend_unavailable","Official storage timeout or failure");}}
    /** Reserved inheritance may be neither added nor removed; leaving it untouched is fine. */
    static boolean reservedInheritanceChanged(Set<Node> before,Set<Node> target) {
        return target.stream().anyMatch(n->n instanceof InheritanceNode inh&&inh.getGroupName().equalsIgnoreCase(RESERVED)&&!before.contains(n))
            || before.stream().anyMatch(n->n instanceof InheritanceNode inh&&inh.getGroupName().equalsIgnoreCase(RESERVED)&&!target.contains(n));
    }
    private PermissionHolder load(PermissionHolderIdentifier id) {if(id.getType().equals("user"))return await(plugin.getStorage().loadUser(UUID.fromString(id.getName()),null));if(id.getType().equals("group"))return await(plugin.getStorage().loadGroup(id.getName())).orElseThrow(()->new BridgeError(409,"holder_missing","Existing holder disappeared"));throw BridgeError.bad("Unsupported holder type");}
    /** Null when the holder does not exist yet: a proposal may create it. */
    private PermissionHolder loadOrNull(PermissionHolderIdentifier id) {try{return load(id);}catch(BridgeError e){if("holder_missing".equals(e.code))return null;throw e;}}
    private Set<Node> nodes(PermissionHolder h) {return Set.copyOf(h.normalData().asSet());}
    /**
     * Append members reported by the caller so the page can show them.
     *
     * These are display entries, not registrations: the username is passed to the
     * storage loader as a hint, which sets it on the in-memory holder without
     * writing anything. A member who already exists keeps its stored name, and an
     * id already present is skipped, so nothing is duplicated or overwritten.
     */
    private void appendMembers(JsonObject body,List<PermissionHolder> holders) {
        if(!body.has("members"))return;
        var array=body.get("members");
        if(!array.isJsonArray())throw BridgeError.bad("members must be an array");
        Set<String> present=new LinkedHashSet<>();
        for(var holder:holders)present.add(holder.getIdentifier().getType()+":"+holder.getIdentifier().getName());
        for(var item:array.getAsJsonArray()){
            if(!item.isJsonObject())throw BridgeError.bad("member must be an object");
            var entry=item.getAsJsonObject();fields(entry,"id","name");
            String id=string(entry,"id");UUID uuid;
            try{uuid=UUID.fromString(id);}catch(Exception invalid){throw BridgeError.bad("Invalid member id");}
            String name=string(entry,"name");
            if(name.isEmpty()||name.length()>16||name.chars().anyMatch(c->c<32||c==127))throw BridgeError.bad("Invalid member name");
            if(!present.add("user:"+uuid))continue;
            if(holders.size()>=500)throw new BridgeError(413,"holder_limit","Holder count exceeds 500");
            holders.add(await(plugin.getStorage().loadUser(uuid,name)));
        }
    }
    @Override public JsonObject create(JsonObject body) {
        ready();fields(body,"owner","botId","contexts","scope","knownPermissions","realtime","contextHints","members");if(body.has("contextHints"))contextHints(body.get("contextHints"));if(body.has("realtime")&&(!body.get("realtime").isJsonPrimitive()||!body.get("realtime").getAsJsonPrimitive().isBoolean()))throw BridgeError.bad("realtime must be boolean");boolean useRealtime=!body.has("realtime")||body.get("realtime").getAsBoolean();UUID owner=owner(body);String bot=string(body,"botId");var ctx=contexts(body);var s=sender(owner,ctx);require(s,"luckperms.editor");
        if(!body.has("scope")||!body.get("scope").isJsonObject())throw BridgeError.bad("scope object required");JsonObject scope=body.getAsJsonObject("scope");fields(scope,"type","id");String type=string(scope,"type");List<PermissionHolder> holders=new ArrayList<>();
        if(type.equals("global")) {
            if(scope.has("id"))throw BridgeError.bad("Global scope has no id");await(plugin.getStorage().loadAllGroups());
            for(var g:api.getGroupManager().getLoadedGroups())if(!g.getName().equalsIgnoreCase(RESERVED))holders.add(me.lucko.luckperms.common.api.implementation.ApiGroup.cast(g));
            Set<UUID> users=await(api.getUserManager().getUniqueUsers());if(users.size()+holders.size()>500)throw new BridgeError(413,"holder_limit","Global holder count exceeds 500");
            for(UUID u:users)holders.add(await(plugin.getStorage().loadUser(u,null)));
            if(holders.stream().noneMatch(h->h.getIdentifier().getType().equals("user")&&h.getIdentifier().getName().equals(owner.toString())))holders.add(ApiUser.cast(s.user));
        } else if(type.equals("user")) {
            UUID u;try{u=UUID.fromString(string(scope,"id"));}catch(Exception e){throw BridgeError.bad("User scope requires UUID");}
            if(!await(api.getUserManager().getUniqueUsers()).contains(u))throw new BridgeError(404,"holder_not_found","Only existing users can be edited");scope.addProperty("id",u.toString());holders.add(load(new PermissionHolderIdentifier("user",u.toString())));require(s,"luckperms.user.editor");
        } else if(type.equals("group")) {
            String id=string(scope,"id").toLowerCase(Locale.ROOT);if(!id.matches("[a-z0-9_\\-]{1,128}"))throw BridgeError.bad("Invalid group id");if(id.equals(RESERVED))throw new BridgeError(403,"protected_group","Reserved group cannot be edited");scope.addProperty("id",id);holders.add(load(new PermissionHolderIdentifier("group",id)));require(s,"luckperms.group.editor");
        } else throw BridgeError.bad("Unknown scope");
        if(holders.size()>500)throw new BridgeError(413,"holder_limit","Holder count exceeds 500");
        CommandPermission editorPermission=type.equals("user")?CommandPermission.USER_EDITOR:type.equals("group")?CommandPermission.GROUP_EDITOR:CommandPermission.EDITOR;
        // Display-only members join before the permission pass, so the official
        // holder checks apply to them exactly as they do to the stored ones.
        if(type.equals("global"))appendMembers(body,holders);
        for(var h:holders)if(ArgumentPermissions.checkViewPerms(plugin,s,editorPermission,h)||ArgumentPermissions.checkGroup(plugin,s,h,ImmutableContextSet.empty()))throw new BridgeError(403,"argument_permission_denied","Official editor view/group permission denied");
        synchronized(applyLock) {
            if(closed)throw new BridgeError(503,"engine_closed","Bridge closed");if(sessions.size()>=cap)throw new BridgeError(503,"session_limit","Session capacity reached");
            WebEditorRequest request=WebEditorRequest.generate(holders,List.of(),s,"lp",plugin);
            if(body.has("knownPermissions")) {if(!body.get("knownPermissions").isJsonArray())throw BridgeError.bad("knownPermissions array required");var a=body.getAsJsonArray("knownPermissions");if(a.size()>10000)throw BridgeError.bad("Too many known permissions");for(var p:a)if(!p.isJsonPrimitive()||!p.getAsJsonPrimitive().isString()||p.getAsString().length()>256)throw BridgeError.bad("Invalid known permission");request.getPayload().add("knownPermissions",a.deepCopy());}
            Map<PermissionHolderIdentifier,Set<Node>> baseline=new LinkedHashMap<>();request.getHolders().forEach((id,n)->baseline.put(id,Set.copyOf(n)));
            Session session=new Session(owner,bot,ctx,scope,baseline);s.session=session;
            if(useRealtime){session.realtime=new RealtimeEditor(plugin,s,request,applyLock,new RealtimeEditor.Boundary(){public boolean valid(){return OfficialEditorEngine.this.valid(active());}private Session active(){Session x=session;while(x.successor!=null)x=x.successor;return x;}public String currentCode(){return active().code;}public void hello(String nonce,String browser){event(active(),"trust_required",nonce,browser,null,-1);}public void connected(){event(active(),"connected",null,null,null,-1);}public void rejected(){event(active(),"rejected",null,null,null,-1);}
                public void failed(Throwable failure){Session x=active();if(failure instanceof BridgeError b&&Set.of("permission_denied","argument_permission_denied").contains(b.code)){event(x,"rejected",null,null,null,-1);x.events.getLast().add("fault",BridgeError.fault(b.code,"apply"));}else{event(x,"closed",null,null,null,-1);BridgeError.secondary(x.events.getLast(),BridgeError.fault("internal_failure","close"));}}
                public void cleanupFailed(){Session x=active();event(x,"closed",null,null,null,-1);BridgeError.secondary(x.events.getLast(),BridgeError.fault("internal_failure","cleanup"));}
                public void closed(){event(active(),"closed",null,null,null,-1);}public void change(String proposalCode){Session x=active();JsonObject b=new JsonObject();b.addProperty("sessionId",x.code);b.addProperty("code",proposalCode);b.addProperty("owner",x.owner.toString());b.addProperty("botId",x.bot);b.add("contexts",contextJson(x.contexts));apply(b);}});try{publicGate();session.realtime.initialize(plugin);session.realtime.append(request);}catch(RateLimit.Limited limited){session.realtime.close();throw RateLimit.refused(limited.seconds);}catch(Exception|LinkageError e){session.realtime.close();throw e instanceof BridgeError b&&b.code.equals("rate_limited")?b:new BridgeError(503,"socket_unavailable","Official socket initialization failed");}}
            String code;try{BridgeError.writing();code=upload(request);}catch(RuntimeException|LinkageError e){if(session.realtime!=null)session.realtime.close();throw e;}
            synchronized(lifecycleGate){
                if(closed){if(session.realtime!=null)session.realtime.stopAdmission();throw new BridgeError(503,"engine_closed","Bridge closed during create");}
                try{plugin.getWebEditorStore().sessions().addNewSession(code,request);
                    session.code=code;session.currentCode=code;Session old=currentSessions.put(session.binding(),session);if(old!=null){session.generation=old.generation+1;if(old.realtime!=null)old.realtime.stopAdmission();}sessions.put(code,session);
                }catch(RuntimeException|LinkageError failure){if(session.realtime!=null)session.realtime.stopAdmission();throw failure;}
            }
            JsonObject out=new JsonObject();out.addProperty("sessionId",code);out.addProperty("url","https://luckperms.net/editor/"+code);out.addProperty("expiresAt",session.expires);out.addProperty("realtime",useRealtime);out.add("scope",scope.deepCopy());JsonObject snapshot=new JsonObject();JsonArray hs=new JsonArray();baseline.forEach((id,n)->{JsonObject h=new JsonObject();h.addProperty("type",id.getType());h.addProperty("id",id.getName());h.add("nodes",NodeJsonSerializer.serializeNodes(n));hs.add(h);});snapshot.add("holders",hs);snapshot.add("tracks",new JsonArray());out.add("snapshot",snapshot);out.addProperty("outcome","completed");out.addProperty("writeAttempted",true);return out;
        }
    }
    /** Escape hatch: the proposal code is self-contained, so no bridge session is required. */
    private JsonObject forceApply(JsonObject body) {
        fields(body,"code","owner","botId","contexts");String code=opaque(body,"code");UUID owner=owner(body);String bot=string(body,"botId");var ctx=contexts(body);
        var s=sender(owner,ctx);require(s,"luckperms.applyedits");
        synchronized(applyLock) {
            if(closed)throw new BridgeError(503,"engine_closed","Bridge closed before official write");
            JsonObject proposal;try{proposal=publicCall(()->plugin.getBytebin().getJsonContent(code).getAsJsonObject());}catch(RuntimeException e){if(e instanceof BridgeError b)throw b;throw new BridgeError(503,"bytebin_unavailable","Unable to fetch official proposal");}
            fields(proposal,"sessionId","changes");String id=string(proposal,"sessionId");
            if(proposal.has("changes")&&!proposal.get("changes").isJsonArray())throw BridgeError.bad("Proposal changes array required");JsonArray changes=proposal.has("changes")?proposal.getAsJsonArray("changes"):new JsonArray();if(changes.size()>500)throw BridgeError.bad("Too many changes");
            Map<PermissionHolderIdentifier,Set<Node>> expected=new LinkedHashMap<>();Map<PermissionHolderIdentifier,PermissionHolder> current=new LinkedHashMap<>();int count=0;
            for(var e:changes) {if(!e.isJsonObject())throw BridgeError.bad("Change must be object");JsonObject c=e.getAsJsonObject();fields(c,"type","id","nodes");String type=string(c,"type"),name=string(c,"id");if(!type.equals("user")&&!type.equals("group"))throw new BridgeError(403,"structural_edit_forbidden","Unsupported holder type");var hi=new PermissionHolderIdentifier(type,name);if(expected.containsKey(hi))throw new BridgeError(403,"scope_expansion","Duplicate holder in proposal");if(type.equals("group")&&name.equalsIgnoreCase(RESERVED))throw new BridgeError(403,"protected_group","Reserved group forbidden");
                if(!c.has("nodes")||!c.get("nodes").isJsonArray())throw BridgeError.bad("nodes array required");Set<Node> target=decodeNodes(c.getAsJsonArray("nodes"));
                PermissionHolder holder=loadOrNull(hi);Set<Node> before=holder==null?Set.of():nodes(holder);
                if(reservedInheritanceChanged(before,target))throw new BridgeError(403,"protected_inheritance","Reserved inheritance cannot change");
                for(Node n:before)if(!target.contains(n))count++;for(Node n:target)if(!before.contains(n))count++;expected.put(hi,target);
            }
            boolean invoked=false;
            try {
                s.refresh();require(s,"luckperms.applyedits");
                if(closed)throw new BridgeError(503,"engine_closed","Bridge closed before official write");
                invoked=true;BridgeError.writing();new WebEditorResponse(code,proposal).apply(plugin,s,null,"lp",false);
                BridgeError.verifying();
                Verification confirmation=verifyStorageResult(expected,k->nodes(load(k)),k->{var h=load(k);if(!nodes(h).equals(expected.get(k)))throw new BridgeError(409,"snapshot_conflict","Holder changed before persistence confirmation");if(h instanceof User u)await(plugin.getStorage().saveUser(u));else if(h instanceof Group g)await(plugin.getStorage().saveGroup(g));else throw new BridgeError(503,"holder_missing","Cannot confirm holder persistence");},()->true,count);
                String status=confirmation.status();JsonObject result=outcome(id,status,count);if(confirmation.fault()!=null)result.add("fault",confirmation.fault());return result;
            } catch(RuntimeException|LinkageError e) {
                if(invoked){JsonObject result=outcome(id,"unknown",count);result.add("fault",BridgeError.reason(e,"verify"));return result;}
                throw e;
            }
        }
    }
    private static boolean forceRequested(JsonObject body) {if(!body.has("force"))return false;var f=body.get("force");if(!f.isJsonPrimitive()||!f.getAsJsonPrimitive().isBoolean())throw BridgeError.bad("force must be boolean");return f.getAsJsonPrimitive().getAsBoolean();}
    @Override public JsonObject apply(JsonObject body) {
        ready();if(forceRequested(body))return forceApply(body);fields(body,"sessionId","code","owner","botId","contexts");String id=opaque(body,"sessionId"),code=opaque(body,"code");UUID owner=owner(body);String bot=string(body,"botId");var ctx=contexts(body);Session session=sessions.get(id);if(session==null)throw new BridgeError(404,"unknown_session","Unknown bridge session");
        synchronized(applyLock) {synchronized(session) {
            if(!session.owner.equals(owner)||!session.bot.equals(bot))throw new BridgeError(403,"session_identity_mismatch","Session identity/context mismatch");if(Instant.now().getEpochSecond()>session.expires)throw new BridgeError(410,"session_expired","Session expired");if(!valid(session))throw new BridgeError(409,"session_not_ready","Replay, stale generation or uncertain outcome; no automatic retry");
            var s=sender(owner,ctx);require(s,"luckperms.applyedits");
            var remote=plugin.getWebEditorStore().sessions().getSession(id);if(remote==null||remote.isCompleted())throw new BridgeError(409,"official_session_unavailable","Official session absent or completed");
            JsonObject proposal;try{proposal=publicCall(()->plugin.getBytebin().getJsonContent(code).getAsJsonObject());}catch(RuntimeException e){if(e instanceof BridgeError b)throw b;throw new BridgeError(503,"bytebin_unavailable","Unable to fetch official proposal");}
            fields(proposal,"sessionId","changes","userDeletions","groupDeletions","trackDeletions");if(!id.equals(string(proposal,"sessionId")))throw new BridgeError(403,"proposal_session_mismatch","Proposal session mismatch");
            if(proposal.has("changes")&&!proposal.get("changes").isJsonArray())throw BridgeError.bad("Proposal changes array required");JsonArray changes=proposal.has("changes")?proposal.getAsJsonArray("changes"):new JsonArray();if(changes.size()>500)throw BridgeError.bad("Too many changes");
            Map<PermissionHolderIdentifier,Set<Node>> expected=new LinkedHashMap<>();Map<PermissionHolderIdentifier,PermissionHolder> current=new LinkedHashMap<>();int count=0;
            // Creation and deletion belong to the official apply. Only what the
            // official command itself requires is re-checked here, so the page keeps
            // supporting new holders exactly as the official editor does.
            for(var e:changes) {if(!e.isJsonObject())throw BridgeError.bad("Change must be object");JsonObject c=e.getAsJsonObject();fields(c,"type","id","nodes");String type=string(c,"type"),name=string(c,"id");if(!type.equals("user")&&!type.equals("group"))throw new BridgeError(403,"structural_edit_forbidden","Unsupported holder type");var hi=new PermissionHolderIdentifier(type,name);if(expected.containsKey(hi))throw new BridgeError(403,"scope_expansion","Duplicate holder in proposal");if(type.equals("group")&&name.equalsIgnoreCase(RESERVED))throw new BridgeError(403,"protected_group","Reserved group forbidden");
                if(!c.has("nodes")||!c.get("nodes").isJsonArray())throw BridgeError.bad("nodes array required");Set<Node> target=decodeNodes(c.getAsJsonArray("nodes"));if(session.rebased&&hi.equals(new PermissionHolderIdentifier("user",session.owner.toString()))){target=rebaseTarget(target,session.wireBaseline.get(hi),session.baseline.get(hi));c.add("nodes",NodeJsonSerializer.serializeNodes(target));}
                PermissionHolder holder=loadOrNull(hi);Set<Node> before=holder==null?Set.of():nodes(holder);
                if(reservedInheritanceChanged(before,target))throw new BridgeError(403,"protected_inheritance","Reserved inheritance cannot change");
                for(Node n:before)if(!target.contains(n))count++;for(Node n:target)if(!before.contains(n))count++;expected.put(hi,target);
            }
            // Concurrency is reported, never refused. Every baseline holder is checked:
            // a full-snapshot proposal rewrites all of them, so drift on a holder we
            // are also writing is exactly what the operator has to see.
            List<String> warnings=new ArrayList<>();
            for(var entry:session.baseline.entrySet()){try{var stale=loadOrNull(entry.getKey());if(stale==null||!nodes(stale).equals(entry.getValue()))warnings.add(entry.getKey().getType()+":"+entry.getKey().getName());}catch(RuntimeException|LinkageError drift){warnings.add(entry.getKey().getType()+":"+entry.getKey().getName());}}
            session.status="applying";boolean invoked=false;
            try {
                // Re-evaluate the official calculator immediately before committing the batch.
                s.refresh();require(s,"luckperms.applyedits");
                if(closed)throw new BridgeError(503,"engine_closed","Bridge closed before official write");
                invoked=true;BridgeError.writing();new WebEditorResponse(code,proposal).apply(plugin,s,null,"lp",false);
                BridgeError.verifying();
                Verification confirmation=verifyStorageResult(expected,k->nodes(load(k)),k->{var h=load(k);if(!nodes(h).equals(expected.get(k)))throw new BridgeError(409,"snapshot_conflict","Holder changed before persistence confirmation");if(h instanceof User u)await(plugin.getStorage().saveUser(u));else if(h instanceof Group g)await(plugin.getStorage().saveGroup(g));else throw new BridgeError(503,"holder_missing","Cannot confirm holder persistence");},remote::isCompleted,count);
                String status=confirmation.status();
                session.status=status.equals("applied")||status.equals("no_changes")?"completed":status.equals("partial")?"failed":"unknown";
                JsonObject result=outcome(id,status,count,warnings);if(confirmation.fault()!=null)result.add("fault",confirmation.fault());session.result=result;final int changesCount=count;
                if(status.equals("applied")||status.equals("no_changes")){
                    if(session.realtime!=null)finishFollowup(result,()->{Session next=followup(session);result.addProperty("newSessionId",next.code);result.addProperty("expiresAt",next.expires);event(session,"applied",null,null,next.code,changesCount);session.realtime.applied(next.code);},()->{if(!result.has("newSessionId"))event(session,"applied",null,null,null,changesCount);event(session,"followup_failed",null,null,null,-1);session.realtime.close();});
                    else event(session,"applied",null,null,null,count);
                }else{event(session,status,null,null,null,count);if(session.realtime!=null)session.realtime.close();}return result;
            } catch(RuntimeException|LinkageError e) {if(session.result!=null){BridgeError.secondary(session.result,BridgeError.fault("internal_failure","cleanup"));BridgeError.diagnostic("internal","cleanup");return session.result;}session.status=invoked?"unknown":"failed";if(invoked){session.result=outcome(id,"unknown",count);session.result.add("fault",BridgeError.reason(e,"verify"));}event(session,invoked?"unknown":"rejected",null,null,null,count);if(session.realtime!=null)session.realtime.close();if(!invoked)throw e;JsonObject result=outcome(id,"unknown",count);result.add("fault",BridgeError.reason(e,"verify"));session.result=result;return result;}
        }}
    }
    private String upload(WebEditorRequest request){
        byte[] payload=request.encode();
        String code=publicCall(()->plugin.getBytebin().postContent(payload,AbstractHttpClient.JSON_TYPE,"editor").key());
        try{
            if(!code.matches("[A-Za-z0-9]{1,128}")||sessions.containsKey(code))throw new BridgeError(503,"incompatible_bytebin_key","Unexpected session key");
            return code;
        }catch(RuntimeException e){throw e;}
    }
    private Session followup(Session previous){if(closed)throw new BridgeError(503,"engine_closed","Bridge closed before followup");if(sessions.size()>=cap)throw new BridgeError(503,"session_limit","Session capacity reached");DelegatedSender sender=sender(previous.owner,previous.contexts);require(sender,"luckperms.editor");List<PermissionHolder> holders=new ArrayList<>();for(var e:previous.baseline.entrySet())holders.add(load(e.getKey()));String type=string(previous.scope,"type");CommandPermission editor=type.equals("user")?CommandPermission.USER_EDITOR:type.equals("group")?CommandPermission.GROUP_EDITOR:CommandPermission.EDITOR;require(sender,editor.getPermission());for(var h:holders)if(ArgumentPermissions.checkViewPerms(plugin,sender,editor,h)||ArgumentPermissions.checkGroup(plugin,sender,h,ImmutableContextSet.empty()))throw new BridgeError(403,"argument_permission_denied","Followup scope no longer authorized");WebEditorRequest request=WebEditorRequest.generate(holders,List.of(),sender,"lp",plugin);previous.realtime.append(request);String code=upload(request);Map<PermissionHolderIdentifier,Set<Node>> baseline=new LinkedHashMap<>();request.getHolders().forEach((id,n)->baseline.put(id,Set.copyOf(n)));Session next=new Session(previous.owner,previous.bot,previous.contexts,previous.scope,baseline);next.code=code;next.currentCode=code;next.generation=previous.generation+1;next.realtime=previous.realtime;sender.session=next;synchronized(lifecycleGate){if(closed)throw new BridgeError(503,"engine_closed","Bridge closed during followup");plugin.getWebEditorStore().sessions().addNewSession(code,request);sessions.put(code,next);previous.successor=next;previous.currentCode=code;currentSessions.put(next.binding(),next);}return next;}
    static JsonArray contextJson(ImmutableContextSet contexts){JsonArray a=new JsonArray();for(var c:contexts){JsonObject o=new JsonObject();o.addProperty("key",c.getKey());o.addProperty("value",c.getValue());a.add(o);}return a;}
    /** Post-official-write confirmation only. Seams cannot bypass any apply authorization. */
    record Verification(String status,JsonObject fault) {}
    static Verification verifyStorageResult(Map<PermissionHolderIdentifier,Set<Node>> expected,
            java.util.function.Function<PermissionHolderIdentifier,Set<Node>> read,java.util.function.Consumer<PermissionHolderIdentifier> save,
            java.util.function.BooleanSupplier completed,int changes){
        int matched=0;JsonObject fault=null;
        for(var e:expected.entrySet())try{
            if(!read.apply(e.getKey()).equals(e.getValue())){if(fault==null)fault=BridgeError.fault("snapshot_conflict","verify");continue;}
            save.accept(e.getKey());if(read.apply(e.getKey()).equals(e.getValue()))matched++;
            else if(fault==null)fault=BridgeError.fault("snapshot_conflict","verify");
        }catch(RuntimeException|LinkageError failure){if(fault==null)fault=BridgeError.reason(failure,"verify");}
        boolean officialCompleted=false;try{officialCompleted=completed.getAsBoolean();}catch(RuntimeException|LinkageError failure){if(fault==null)fault=BridgeError.reason(failure,"verify");}
        if(fault==null&&matched==expected.size()&&officialCompleted)return new Verification(changes==0?"no_changes":"applied",null);
        return new Verification(matched>0?"partial":"unknown",fault==null?BridgeError.fault("backend_unavailable","verify"):fault);
    }
    static void finishFollowup(JsonObject result,Runnable followup,Runnable failed){
        try{followup.run();}catch(RuntimeException|LinkageError failure){result.addProperty("followupFailed",true);BridgeError.secondary(result,BridgeError.reason(failure,"followup"));try{failed.run();}catch(RuntimeException|LinkageError cleanupFailure){BridgeError.secondary(result,BridgeError.fault("internal_failure","cleanup"));BridgeError.diagnostic("internal","cleanup");}}
    }
    static JsonObject outcome(String id,String status,int changes) {return outcome(id,status,changes,null);}
    static JsonObject outcome(String id,String status,int changes,List<String> warnings) {JsonObject o=new JsonObject();o.addProperty("sessionId",id);o.addProperty("status",status);o.addProperty("changes",changes);o.addProperty("retryable",false);o.addProperty("outcome",status.equals("applied")||status.equals("no_changes")?"completed":status);o.addProperty("writeAttempted",true);if(warnings!=null&&!warnings.isEmpty()){JsonArray a=new JsonArray();for(String w:warnings)a.add(w);o.add("warnings",a);}if(status.equals("partial")||status.equals("unknown"))o.add("fault",BridgeError.fault("backend_unavailable","verify"));return o;}
    static Set<Node> decodeNodes(JsonArray array) {if(array==null||array.size()>10000)throw BridgeError.bad("Invalid node array");for(var e:array){if(!e.isJsonObject())throw BridgeError.bad("Node must be object");var o=e.getAsJsonObject();fields(o,"type","key","value","expiry","context");string(o,"key");if(!o.has("value")||!o.get("value").isJsonPrimitive()||!o.get("value").getAsJsonPrimitive().isBoolean())throw BridgeError.bad("Boolean node value required");}for(var e:array){var o=e.getAsJsonObject();if(o.has("expiry")){var ex=o.get("expiry");if(!ex.isJsonPrimitive()||!ex.getAsJsonPrimitive().isNumber()||!ex.toString().matches("[0-9]{1,12}"))throw BridgeError.bad("Expiry must be a nonnegative integer epoch second");try{Instant.ofEpochSecond(ex.getAsLong());}catch(Exception err){throw BridgeError.bad("Expiry out of range");}}if(o.has("context")){if(!o.get("context").isJsonObject())throw BridgeError.bad("Node context must be object");var c=o.getAsJsonObject("context");if(c.size()>64)throw BridgeError.bad("Too many node contexts");for(var v:c.entrySet()){if(v.getKey().isBlank()||v.getKey().length()>256)throw BridgeError.bad("Invalid context key");var j=v.getValue();if(j.isJsonPrimitive()&&j.getAsJsonPrimitive().isString()){if(j.getAsString().isBlank()||j.getAsString().length()>256)throw BridgeError.bad("Invalid context value");}else if(j.isJsonArray()){if(j.getAsJsonArray().size()>64)throw BridgeError.bad("Too many context values");Set<String> values=new HashSet<>();for(var item:j.getAsJsonArray())if(!item.isJsonPrimitive()||!item.getAsJsonPrimitive().isString()||item.getAsString().isBlank()||item.getAsString().length()>256||!values.add(item.getAsString()))throw BridgeError.bad("Invalid or duplicate context value");}else throw BridgeError.bad("Context values must be strings or string arrays");}}}Set<Node> result=NodeJsonSerializer.deserializeNodes(array);if(result.size()!=array.size())throw BridgeError.bad("Duplicate or invalid normalized nodes");return Set.copyOf(result);}
    private final class DelegatedSender implements Sender {
        final UUID owner;final ImmutableContextSet contexts;net.luckperms.api.model.user.User user;Session session;
        DelegatedSender(UUID owner,ImmutableContextSet contexts){this.owner=owner;this.contexts=contexts;refresh();}
        void refresh(){user=await(api.getUserManager().loadUser(owner));user.getCachedData().invalidate();}
        public LuckPermsPlugin getPlugin(){return plugin;}public String getName(){return "NoneBot:"+owner;}public UUID getUniqueId(){return owner;}
        // Do not emit bytebin/session codes or credentials from official translated messages.
        public void sendMessage(Component c){if(session!=null&&session.realtime!=null)session.realtime.senderMessage(c);}
        public boolean isValid(){synchronized(applyLock){Session x=session;while(x!=null&&x.successor!=null)x=x.successor;return x==null?!closed:valid(x);}}
        public Tristate getPermissionValue(String permission){if(session!=null)refresh();return user.getCachedData().getPermissionData(QueryOptions.contextual(contexts)).checkPermission(permission);}
        public boolean hasPermission(String p){return getPermissionValue(p)==Tristate.TRUE;}public boolean hasPermission(CommandPermission p){return hasPermission(p.getPermission());}
        public void performCommand(String command){throw new UnsupportedOperationException("Console/arbitrary commands are forbidden");}public boolean isConsole(){return false;}
    }
}
