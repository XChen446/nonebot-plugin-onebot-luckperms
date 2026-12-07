package org.oblp.editorbridge;

import com.google.gson.JsonObject;
import java.net.http.HttpClient;
import java.util.List;

/** Runs the actual selected constructor, exact load guard and HTTP wire identity, without public sockets. */
public final class ProfileTests {
    static int checks;
    static void check(boolean ok){checks++;if(!ok)throw new AssertionError("profile check "+checks);}
    /** Strict test-only API fixture: health must not load owners, create groups or initialize sockets. */
    static final class HealthFixture {
        volatile boolean running;volatile RuntimeException healthFailure;volatile int healthCalls,groupQueries,groupLoads,sideEffects;
        final net.luckperms.api.platform.Health health=new net.luckperms.api.platform.Health(){
            public boolean isHealthy(){return running;}
            public java.util.Map<String,Object> getDetails(){return java.util.Map.of("running",running);}
        };
        final net.luckperms.api.model.group.GroupManager groups=proxy(net.luckperms.api.model.group.GroupManager.class,(p,m,a)->{
            if(m.getName().equals("loadGroup")&&a.length==1&&a[0].equals("default")){groupLoads++;return java.util.concurrent.CompletableFuture.completedFuture(java.util.Optional.empty());}
            return unexpected(m);
        });
        final net.luckperms.api.platform.PluginMetadata metadata=proxy(net.luckperms.api.platform.PluginMetadata.class,(p,m,a)->{
            if(m.getName().equals("getVersion"))return LpProfile.VERSION;return unexpected(m);
        });
        final net.luckperms.api.LuckPerms api=proxy(net.luckperms.api.LuckPerms.class,(p,m,a)->switch(m.getName()){
            case "runHealthCheck"->{healthCalls++;if(healthFailure!=null)throw healthFailure;yield health;}
            case "getGroupManager"->{groupQueries++;yield groups;}
            case "getPluginMetadata"->metadata;
            default->unexpected(m);
        });
        Object unexpected(java.lang.reflect.Method method){sideEffects++;throw new AssertionError("Unexpected health side effect: "+method);}
        void cachePlugin(OfficialEditorEngine engine)throws Exception{
            var field=OfficialEditorEngine.class.getDeclaredField("plugin");field.setAccessible(true);
            field.set(engine,proxy(me.lucko.luckperms.common.plugin.LuckPermsPlugin.class,(p,m,a)->unexpected(m)));
        }
    }
    static <T>T proxy(Class<T> type,java.lang.reflect.InvocationHandler handler){return type.cast(java.lang.reflect.Proxy.newProxyInstance(type.getClassLoader(),new Class<?>[]{type},handler));}
    static void officialHealth()throws Exception{
        HealthFixture fixture=new HealthFixture();OfficialEditorEngine engine=new OfficialEditorEngine(fixture.api);
        try(var server=new BridgeServer(engine,new BridgeServer.Config("127.0.0.1",0,"official-health-key",5))){
            server.start();var client=HttpClient.newHttpClient();String base="http://127.0.0.1:"+server.port();
            // Startup false must not discover the default group or touch any owner/storage/socket API.
            var initial=BridgeTests.send(client,base,"/health","GET","Bearer official-health-key",null);
            check(initial.statusCode()==200&&!BridgeTests.json(initial.body()).get("healthy").getAsBoolean());
            check(fixture.healthCalls==1&&fixture.groupQueries==0&&fixture.groupLoads==0&&fixture.sideEffects==0);
            fixture.cachePlugin(engine);fixture.running=true;
            var running=BridgeTests.send(client,base,"/health","GET","Bearer official-health-key",null);
            check(running.statusCode()==200&&BridgeTests.json(running.body()).get("healthy").getAsBoolean());
            check(BridgeTests.json(running.body()).get("luckPermsVersion").getAsString().equals(LpProfile.VERSION));
            // A cached plugin from an earlier healthy probe must not hide official shutdown.
            fixture.running=false;
            var stopped=BridgeTests.send(client,base,"/health","GET","Bearer official-health-key",null);
            check(stopped.statusCode()==200&&!BridgeTests.json(stopped.body()).get("healthy").getAsBoolean());
            check(fixture.healthCalls==3&&fixture.groupQueries==0&&fixture.groupLoads==0&&fixture.sideEffects==0);
        }finally{engine.close();}
        HealthFixture missing=new HealthFixture();missing.running=true;OfficialEditorEngine notReady=new OfficialEditorEngine(missing.api);
        try{check(!notReady.healthy());check(missing.healthCalls==1&&missing.groupQueries==1&&missing.groupLoads==1&&missing.sideEffects==0);}
        finally{notReady.close();}
    }
    public static void main(String[] args)throws Exception {
        officialHealth();
        check(LpProfile.ID.equals("lp-"+LpProfile.VERSION));
        LpProfile.requireVersion(LpProfile.VERSION);
        check(!LpProfile.degraded());
        // A different engine version must load degraded instead of being refused:
        // refusing would remove the entire editor rather than the endpoints that
        // still work. Malformed versions are recorded the same way.
        for(String v:List.of("5.5.14","5.5.16","5.5.94","5.5.93-bootstrap","unknown",LpProfile.VERSION.equals("5.5.15")?"5.5.93":"5.5.15")) {
            LpProfile.requireVersion(v);
            check(LpProfile.degraded());
        }
        LpProfile.requireVersion(LpProfile.VERSION);
        check(!LpProfile.degraded());
        int[] calls={0};var client=LpProfile.transport(listener->{calls[0]++;return null;});
        check(client!=null);check(client.createSocket(null)==null&&calls[0]==1);
        // A distinct fixture version proves the HTTP handler does not substitute compile-time VERSION.
        BridgeServer.Engine engine=new BridgeServer.Engine(){public String luckPermsVersion(){return "actual-runtime-fixture";} public JsonObject create(JsonObject b){return b;}public JsonObject apply(JsonObject b){return b;}};
        try(var server=new BridgeServer(engine,new BridgeServer.Config("127.0.0.1",0,"profile-test-key",5))) {
            server.start();var response=BridgeTests.send(HttpClient.newHttpClient(),"http://127.0.0.1:"+server.port(),"/health","GET","Bearer profile-test-key",null);
            check(response.statusCode()==200);var health=BridgeTests.json(response.body());
            check(health.get("luckPermsVersion").getAsString().equals("actual-runtime-fixture"));
            check(health.get("profile").getAsString().equals(LpProfile.ID));
            check(health.get("version").getAsString().equals("2")&&health.get("mode").getAsString().equals("trust_realtime"));
        }
        System.out.println("PASS "+checks+" exact profile/constructor/health checks "+LpProfile.ID);
    }
}
