package org.oblp.editorbridge;

import com.google.gson.JsonObject;
import java.net.http.HttpClient;
import java.util.List;

/** Runs the actual selected constructor, exact load guard and HTTP wire identity, without public sockets. */
public final class ProfileTests {
    static int checks;
    static void check(boolean ok){checks++;if(!ok)throw new AssertionError("profile check "+checks);}
    public static void main(String[] args)throws Exception {
        check(LpProfile.ID.equals("lp-"+LpProfile.VERSION));
        LpProfile.requireVersion(LpProfile.VERSION);check(true);
        for(String v:List.of("5.5.14","5.5.16","5.5.94","5.5.93-bootstrap","unknown",LpProfile.VERSION.equals("5.5.15")?"5.5.93":"5.5.15")) {
            try{LpProfile.requireVersion(v);throw new AssertionError("wrong version accepted");}catch(IllegalStateException expected){check(expected.getMessage().contains(LpProfile.ID));}
        }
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
