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
    private final int cap=256;

    private static final class Session {
        final UUID owner;final String bot;final ImmutableContextSet contexts;final JsonObject scope;final long expires;
        final Map<PermissionHolderIdentifier,Set<Node>> baseline;String status="ready";
        Session(UUID owner,String bot,ImmutableContextSet contexts,JsonObject scope,Map<PermissionHolderIdentifier,Set<Node>> baseline) {this.owner=owner;this.bot=bot;this.contexts=contexts;this.scope=scope.deepCopy();this.baseline=baseline;expires=Instant.now().getEpochSecond()+900;}
    }
    OfficialEditorEngine(LuckPerms api) {this.api=api;}
    private synchronized void ready() {if(plugin!=null)return;var group=await(api.getGroupManager().loadGroup("default")).orElseThrow(()->new BridgeError(503,"backend_not_ready","Official initial storage is not ready; existing default group required"));plugin=me.lucko.luckperms.common.api.implementation.ApiGroup.cast(group).getPlugin();}
    @Override public boolean healthy() {try{ready();return true;}catch(RuntimeException e){return false;}catch(LinkageError e){System.err.println("OBLP bridge internal linkage incompatible type="+e.getClass().getName());return false;}}
    static String string(JsonObject o,String key) {if(!o.has(key)||!o.get(key).isJsonPrimitive()||!o.get(key).getAsJsonPrimitive().isString()) throw BridgeError.bad("String field required: "+key);String s=o.get(key).getAsString();if(s.isBlank()||s.length()>256) throw BridgeError.bad("Invalid string: "+key);return s;}
    static void fields(JsonObject o,String... allowed) {Set<String> a=Set.of(allowed);for(String k:o.keySet())if(!a.contains(k))throw BridgeError.bad("Unknown field: "+k);}
    static String opaque(JsonObject o,String key) {String s=string(o,key);if(!s.matches("[A-Za-z0-9]{1,128}"))throw BridgeError.bad("Invalid opaque code");return s;}
    static UUID owner(JsonObject o) {try {UUID id=UUID.fromString(string(o,"owner"));if(!id.toString().equalsIgnoreCase(string(o,"owner"))||id.equals(Sender.CONSOLE_UUID))throw BridgeError.bad("Canonical non-console owner UUID required");return id;}catch(IllegalArgumentException e){throw BridgeError.bad("Invalid owner UUID");}}
    static ImmutableContextSet contexts(JsonObject o) {if(!o.has("contexts")||!o.get("contexts").isJsonArray())throw BridgeError.bad("contexts array required");JsonArray a=o.getAsJsonArray("contexts");if(a.size()>64)throw BridgeError.bad("Too many contexts");var b=ImmutableContextSet.builder();for(var e:a){if(!e.isJsonObject())throw BridgeError.bad("Context entry must be object");var c=e.getAsJsonObject();fields(c,"key","value");b.add(string(c,"key"),string(c,"value"));}return b.build();}
    private DelegatedSender sender(UUID id,ImmutableContextSet contexts) {return new DelegatedSender(id,contexts);}
    private static void require(Sender s,String permission) {if(!s.hasPermission(permission))throw new BridgeError(403,"permission_denied","Official permission denied: "+permission);}
    private <T>T await(CompletableFuture<T> f) {try{return f.get(30,TimeUnit.SECONDS);}catch(Exception e){throw new BridgeError(503,"backend_unavailable","Official storage timeout or failure");}}
    private PermissionHolder load(PermissionHolderIdentifier id) {if(id.getType().equals("user"))return await(plugin.getStorage().loadUser(UUID.fromString(id.getName()),null));if(id.getType().equals("group"))return await(plugin.getStorage().loadGroup(id.getName())).orElseThrow(()->new BridgeError(409,"holder_missing","Existing holder disappeared"));throw BridgeError.bad("Unsupported holder type");}
    private Set<Node> nodes(PermissionHolder h) {return Set.copyOf(h.normalData().asSet());}
    private void argumentChecks(DelegatedSender s,PermissionHolder h,CommandPermission p) {if(ArgumentPermissions.checkModifyPerms(plugin,s,p,h)||ArgumentPermissions.checkGroup(plugin,s,h,ImmutableContextSet.empty()))throw new BridgeError(403,"argument_permission_denied","Official holder argument permission denied");}
    @Override public JsonObject create(JsonObject body) {
        ready();fields(body,"owner","botId","contexts","scope","knownPermissions");UUID owner=owner(body);String bot=string(body,"botId");var ctx=contexts(body);var s=sender(owner,ctx);require(s,"luckperms.editor");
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
        for(var h:holders)if(ArgumentPermissions.checkViewPerms(plugin,s,editorPermission,h)||ArgumentPermissions.checkGroup(plugin,s,h,ImmutableContextSet.empty()))throw new BridgeError(403,"argument_permission_denied","Official editor view/group permission denied");
        synchronized(sessions) {
            long now=Instant.now().getEpochSecond();sessions.entrySet().removeIf(e->e.getValue().expires<now&&!e.getValue().status.equals("applying"));if(sessions.size()>=cap)throw new BridgeError(503,"session_limit","Session capacity reached");
            WebEditorRequest request=WebEditorRequest.generate(holders,List.of(),s,"lp",plugin);
            if(body.has("knownPermissions")) {if(!body.get("knownPermissions").isJsonArray())throw BridgeError.bad("knownPermissions array required");var a=body.getAsJsonArray("knownPermissions");if(a.size()>10000)throw BridgeError.bad("Too many known permissions");for(var p:a)if(!p.isJsonPrimitive()||!p.getAsJsonPrimitive().isString()||p.getAsString().length()>256)throw BridgeError.bad("Invalid known permission");request.getPayload().add("knownPermissions",a.deepCopy());}
            String code;try{System.err.println("OBLP bytebin upload host="+java.net.URI.create(plugin.getBytebin().getUrl()).getHost());code=plugin.getBytebin().postContent(request.encode(),AbstractHttpClient.JSON_TYPE,"editor").key();}catch(Exception e){System.err.println("OBLP bytebin upload failure type="+e.getClass().getName());if(e.getCause()!=null)System.err.println("OBLP bytebin cause type="+e.getCause().getClass().getName());if(e instanceof me.lucko.luckperms.common.http.UnsuccessfulRequestException failure)System.err.println("OBLP bytebin HTTP status="+failure.getResponse().code());throw new BridgeError(503,"bytebin_unavailable","Official bytebin upload failed");}
            if(!code.matches("[A-Za-z0-9]{1,128}"))throw new BridgeError(503,"incompatible_bytebin_key","Unexpected official session key");
            plugin.getWebEditorStore().sessions().addNewSession(code,request);
            Map<PermissionHolderIdentifier,Set<Node>> baseline=new LinkedHashMap<>();request.getHolders().forEach((id,n)->baseline.put(id,Set.copyOf(n)));
            Session session=new Session(owner,bot,ctx,scope,baseline);sessions.put(code,session);
            JsonObject out=new JsonObject();out.addProperty("sessionId",code);out.addProperty("url","https://luckperms.net/editor/"+code);out.addProperty("expiresAt",session.expires);out.add("scope",scope.deepCopy());JsonObject snapshot=new JsonObject();JsonArray hs=new JsonArray();baseline.forEach((id,n)->{JsonObject h=new JsonObject();h.addProperty("type",id.getType());h.addProperty("id",id.getName());h.add("nodes",NodeJsonSerializer.serializeNodes(n));hs.add(h);});snapshot.add("holders",hs);snapshot.add("tracks",new JsonArray());out.add("snapshot",snapshot);return out;
        }
    }
    @Override public JsonObject apply(JsonObject body) {
        ready();fields(body,"sessionId","code","owner","botId","contexts");String id=opaque(body,"sessionId"),code=opaque(body,"code");UUID owner=owner(body);String bot=string(body,"botId");var ctx=contexts(body);Session session=sessions.get(id);if(session==null)throw new BridgeError(404,"unknown_session","Unknown bridge session");
        synchronized(applyLock) {synchronized(session) {
            if(!session.owner.equals(owner)||!session.bot.equals(bot))throw new BridgeError(403,"session_identity_mismatch","Session identity/context mismatch");if(Instant.now().getEpochSecond()>session.expires)throw new BridgeError(410,"session_expired","Session expired");if(!session.status.equals("ready"))throw new BridgeError(409,"session_not_ready","Replay or uncertain outcome; no automatic retry");
            var s=sender(owner,ctx);require(s,"luckperms.applyedits");
            var remote=plugin.getWebEditorStore().sessions().getSession(id);if(remote==null||remote.isCompleted())throw new BridgeError(409,"official_session_unavailable","Official session absent or completed");
            JsonObject proposal;try{proposal=plugin.getBytebin().getJsonContent(code).getAsJsonObject();}catch(Exception e){throw new BridgeError(503,"bytebin_unavailable","Unable to fetch official proposal");}
            fields(proposal,"sessionId","changes","userDeletions","groupDeletions","trackDeletions");if(!id.equals(string(proposal,"sessionId")))throw new BridgeError(403,"proposal_session_mismatch","Proposal session mismatch");for(String k:List.of("userDeletions","groupDeletions","trackDeletions"))if(proposal.has(k)&&(!proposal.get(k).isJsonArray()||proposal.getAsJsonArray(k).size()!=0))throw new BridgeError(403,"structural_edit_forbidden","All holder/track deletions forbidden");
            if(proposal.has("changes")&&!proposal.get("changes").isJsonArray())throw BridgeError.bad("Proposal changes array required");JsonArray changes=proposal.has("changes")?proposal.getAsJsonArray("changes"):new JsonArray();if(changes.size()>500)throw BridgeError.bad("Too many changes");
            Map<PermissionHolderIdentifier,Set<Node>> expected=new LinkedHashMap<>();Map<PermissionHolderIdentifier,PermissionHolder> current=new LinkedHashMap<>();int count=0;
            // Full baseline comparison, including unchanged holders, before any official write.
            for(var entry:session.baseline.entrySet()) {var h=load(entry.getKey());if(h==null||!nodes(h).equals(entry.getValue()))throw new BridgeError(409,"snapshot_conflict","Holder changed since session creation");current.put(entry.getKey(),h);}
            for(var e:changes) {if(!e.isJsonObject())throw BridgeError.bad("Change must be object");JsonObject c=e.getAsJsonObject();fields(c,"type","id","nodes");String type=string(c,"type"),name=string(c,"id");if(!type.equals("user")&&!type.equals("group"))throw new BridgeError(403,"structural_edit_forbidden","Tracks/new holder types forbidden");var hi=new PermissionHolderIdentifier(type,name);if(!session.baseline.containsKey(hi)||expected.containsKey(hi))throw new BridgeError(403,"scope_expansion","Unknown or duplicate holder outside session scope");if(type.equals("group")&&name.equalsIgnoreCase(RESERVED))throw new BridgeError(403,"protected_group","Reserved group forbidden");
                if(!c.has("nodes")||!c.get("nodes").isJsonArray())throw BridgeError.bad("nodes array required");Set<Node> target=decodeNodes(c.getAsJsonArray("nodes"));Set<Node> before=session.baseline.get(hi);argumentChecks(s,current.get(hi),CommandPermission.APPLY_EDITS);
                for(Node n:before)if(!target.contains(n)){checkChangedNode(s,current.get(hi),n,false);count++;}for(Node n:target)if(!before.contains(n)){checkChangedNode(s,current.get(hi),n,true);count++;}expected.put(hi,target);
            }
            session.status="applying";boolean invoked=false;
            try {
                // Re-evaluate the official calculator immediately before committing the batch.
                s.refresh();require(s,"luckperms.applyedits");for(var e:expected.entrySet()){argumentChecks(s,current.get(e.getKey()),CommandPermission.APPLY_EDITS);Set<Node> before=session.baseline.get(e.getKey());for(Node n:before)if(!e.getValue().contains(n))checkChangedNode(s,current.get(e.getKey()),n,false);for(Node n:e.getValue())if(!before.contains(n))checkChangedNode(s,current.get(e.getKey()),n,true);}
                for(var entry:session.baseline.entrySet())if(!nodes(load(entry.getKey())).equals(entry.getValue()))throw new BridgeError(409,"snapshot_conflict","Holder changed immediately before apply");
                invoked=true;new WebEditorResponse(code,proposal).apply(plugin,s,null,"lp",false);
                int matched=0;for(var e:expected.entrySet()){var h=load(e.getKey());if(!nodes(h).equals(e.getValue()))continue;if(h instanceof User u)await(plugin.getStorage().saveUser(u));else if(h instanceof Group g)await(plugin.getStorage().saveGroup(g));var read=load(e.getKey());if(nodes(read).equals(e.getValue()))matched++;}
                String status=matched==expected.size()&&remote.isCompleted()?(count==0?"no_changes":"applied"):(matched>0?"partial":"unknown");session.status=status.equals("applied")||status.equals("no_changes")?"completed":status.equals("partial")?"failed":"unknown";return outcome(id,status,count);
            } catch(RuntimeException e) {session.status=invoked?"unknown":"failed";if(!invoked)throw e;return outcome(id,"unknown",count);}
        }}
    }
    static JsonObject outcome(String id,String status,int changes) {JsonObject o=new JsonObject();o.addProperty("sessionId",id);o.addProperty("status",status);o.addProperty("changes",changes);o.addProperty("retryable",false);return o;}
    static Set<Node> decodeNodes(JsonArray array) {if(array==null||array.size()>10000)throw BridgeError.bad("Invalid node array");for(var e:array){if(!e.isJsonObject())throw BridgeError.bad("Node must be object");var o=e.getAsJsonObject();fields(o,"type","key","value","expiry","context");string(o,"key");if(!o.has("value")||!o.get("value").isJsonPrimitive()||!o.get("value").getAsJsonPrimitive().isBoolean())throw BridgeError.bad("Boolean node value required");}for(var e:array){var o=e.getAsJsonObject();if(o.has("expiry")){var ex=o.get("expiry");if(!ex.isJsonPrimitive()||!ex.getAsJsonPrimitive().isNumber()||!ex.toString().matches("[0-9]{1,12}"))throw BridgeError.bad("Expiry must be a nonnegative integer epoch second");try{Instant.ofEpochSecond(ex.getAsLong());}catch(Exception err){throw BridgeError.bad("Expiry out of range");}}if(o.has("context")){if(!o.get("context").isJsonObject())throw BridgeError.bad("Node context must be object");var c=o.getAsJsonObject("context");if(c.size()>64)throw BridgeError.bad("Too many node contexts");for(var v:c.entrySet()){if(v.getKey().isBlank()||v.getKey().length()>256)throw BridgeError.bad("Invalid context key");var j=v.getValue();if(j.isJsonPrimitive()&&j.getAsJsonPrimitive().isString()){if(j.getAsString().isBlank()||j.getAsString().length()>256)throw BridgeError.bad("Invalid context value");}else if(j.isJsonArray()){if(j.getAsJsonArray().size()>64)throw BridgeError.bad("Too many context values");Set<String> values=new HashSet<>();for(var item:j.getAsJsonArray())if(!item.isJsonPrimitive()||!item.getAsJsonPrimitive().isString()||item.getAsString().isBlank()||item.getAsString().length()>256||!values.add(item.getAsString()))throw BridgeError.bad("Invalid or duplicate context value");}else throw BridgeError.bad("Context values must be strings or string arrays");}}}Set<Node> result=NodeJsonSerializer.deserializeNodes(array);if(result.size()!=array.size())throw BridgeError.bad("Duplicate or invalid normalized nodes");return Set.copyOf(result);}
    static void checkNode(Sender s,PermissionHolderIdentifier holder,Node n,boolean adding) {
        if(n instanceof InheritanceNode p&&p.getGroupName().equalsIgnoreCase(RESERVED))throw new BridgeError(403,"protected_inheritance","Reserved inheritance cannot change");String prefix="luckperms."+holder.getType()+".";String permission;
        if(n instanceof PermissionNode)permission=prefix+"permission."+(adding?(n.hasExpiry()?"settemp":"set"):(n.hasExpiry()?"unsettemp":"unset"));
        else if(n instanceof InheritanceNode){simpleStructuralNode(n);permission=prefix+"parent."+(adding?"add":"remove");}
        else if(n instanceof WeightNode&&holder.getType().equals("group")){simpleStructuralNode(n);permission="luckperms.group.setweight";}
        else if(n instanceof DisplayNameNode&&holder.getType().equals("group")){simpleStructuralNode(n);permission="luckperms.group.setdisplayname";}
        else throw new BridgeError(403,"node_edit_unsupported","Changed node category is not supported in phase one");require(s,permission);
    }
    static void simpleStructuralNode(Node n) {if(n.hasExpiry()||!n.getValue())throw new BridgeError(403,"node_edit_unsupported","Temporary or false inheritance/weight/display edits unsupported");}
    static CommandPermission nodeCommand(PermissionHolderIdentifier holder,Node n,boolean adding) {
        boolean user=holder.getType().equals("user");
        if(n instanceof PermissionNode)return user?(adding?(n.hasExpiry()?CommandPermission.USER_PERM_SET_TEMP:CommandPermission.USER_PERM_SET):(n.hasExpiry()?CommandPermission.USER_PERM_UNSET_TEMP:CommandPermission.USER_PERM_UNSET)):(adding?(n.hasExpiry()?CommandPermission.GROUP_PERM_SET_TEMP:CommandPermission.GROUP_PERM_SET):(n.hasExpiry()?CommandPermission.GROUP_PERM_UNSET_TEMP:CommandPermission.GROUP_PERM_UNSET));
        if(n instanceof InheritanceNode)return user?(adding?CommandPermission.USER_PARENT_ADD:CommandPermission.USER_PARENT_REMOVE):(adding?CommandPermission.GROUP_PARENT_ADD:CommandPermission.GROUP_PARENT_REMOVE);
        if(n instanceof WeightNode&&!user)return CommandPermission.GROUP_SET_WEIGHT;
        if(n instanceof DisplayNameNode&&!user)return CommandPermission.GROUP_SET_DISPLAY_NAME;
        throw new BridgeError(403,"node_edit_unsupported","Changed node category unsupported");
    }
    private void checkChangedNode(DelegatedSender s,PermissionHolder h,Node n,boolean adding) {
        checkNode(s,h.getIdentifier(),n,adding);CommandPermission command=nodeCommand(h.getIdentifier(),n,adding);
        if(ArgumentPermissions.checkModifyPerms(plugin,s,command,h))throw new BridgeError(403,"argument_permission_denied","Official changed-node holder permission denied");
        if(n instanceof PermissionNode||n instanceof InheritanceNode){String argument=n instanceof InheritanceNode parent?parent.getGroupName():n.getKey();
            if(ArgumentPermissions.checkContext(plugin,s,command,n.getContexts())||ArgumentPermissions.checkGroup(plugin,s,h,n.getContexts())||ArgumentPermissions.checkArguments(plugin,s,command,argument))throw new BridgeError(403,"argument_permission_denied","Official changed-node argument/context permission denied");
            if(n instanceof InheritanceNode parent&&ArgumentPermissions.checkGroup(plugin,s,parent.getGroupName(),n.getContexts()))throw new BridgeError(403,"argument_permission_denied","Official inheritance target membership denied");
        }
    }
    private final class DelegatedSender implements Sender {
        final UUID owner;final ImmutableContextSet contexts;net.luckperms.api.model.user.User user;
        DelegatedSender(UUID owner,ImmutableContextSet contexts){this.owner=owner;this.contexts=contexts;refresh();}
        void refresh(){user=await(api.getUserManager().loadUser(owner));user.getCachedData().invalidate();}
        public LuckPermsPlugin getPlugin(){return plugin;}public String getName(){return "NoneBot:"+owner;}public UUID getUniqueId(){return owner;}
        // Do not emit bytebin/session codes or credentials from official translated messages.
        public void sendMessage(Component c){}
        public Tristate getPermissionValue(String permission){return user.getCachedData().getPermissionData(QueryOptions.contextual(contexts)).checkPermission(permission);}
        public boolean hasPermission(String p){return getPermissionValue(p)==Tristate.TRUE;}public boolean hasPermission(CommandPermission p){return hasPermission(p.getPermission());}
        public void performCommand(String command){throw new UnsupportedOperationException("Console/arbitrary commands are forbidden");}public boolean isConsole(){return false;}
    }
}
