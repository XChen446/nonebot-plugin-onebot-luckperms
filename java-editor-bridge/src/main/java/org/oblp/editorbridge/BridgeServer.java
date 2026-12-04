package org.oblp.editorbridge;

import com.google.gson.*;
import com.sun.net.httpserver.*;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.concurrent.*;
import java.io.*;

final class BridgeServer implements AutoCloseable {
    interface Engine { JsonObject create(JsonObject body); JsonObject apply(JsonObject body); default JsonObject trust(JsonObject body){throw new BridgeError(503,"unsupported","Trust unavailable");} default JsonObject events(JsonObject body){throw new BridgeError(503,"unsupported","Events unavailable");} default boolean healthy(){return true;} default void close(){} }
    record Config(String listen, int port, String key, int timeoutSeconds) {
        Config { if (key == null || key.isBlank()) throw new IllegalArgumentException("OBLP_EDITOR_BRIDGE_KEY is required"); if(port < 0 || port > 65535 || timeoutSeconds < 1 || timeoutSeconds > 120) throw new IllegalArgumentException("Invalid bridge bounds"); }
        static Config environment() { return new Config(env("OBLP_EDITOR_BRIDGE_LISTEN", "127.0.0.1"), Integer.parseInt(env("OBLP_EDITOR_BRIDGE_PORT", "8081")), System.getenv("OBLP_EDITOR_BRIDGE_KEY"), Integer.parseInt(env("OBLP_EDITOR_BRIDGE_TIMEOUT", "30"))); }
        static String env(String key,String fallback) { var v=System.getenv(key); return v==null?fallback:v; }
    }
    private final Engine engine;
    private final Config config;
    private final HttpServer server;
    private final ExecutorService requests = new ThreadPoolExecutor(4,4,0,TimeUnit.SECONDS,new ArrayBlockingQueue<>(32),new ThreadPoolExecutor.AbortPolicy());
    private final ExecutorService operations = new ThreadPoolExecutor(4,4,0,TimeUnit.SECONDS,new ArrayBlockingQueue<>(16),new ThreadPoolExecutor.AbortPolicy());
    private final ScheduledExecutorService deadlines = Executors.newSingleThreadScheduledExecutor();
    private final byte[] keyHash;
    BridgeServer(Engine engine,Config config) throws Exception {
        this.engine=engine; this.config=config; keyHash=sha(config.key());
        // JDK server request/response deadlines are global properties, set before creation.
        System.setProperty("sun.net.httpserver.maxReqTime",Integer.toString(config.timeoutSeconds()));
        System.setProperty("sun.net.httpserver.maxRspTime",Integer.toString(config.timeoutSeconds()+5));
        server=HttpServer.create(new InetSocketAddress(config.listen(),config.port()),32);
        server.createContext("/",this::handle); server.setExecutor(requests);
    }
    void start() { server.start(); }
    int port() { return server.getAddress().getPort(); }
    static byte[] sha(String text) { try { return MessageDigest.getInstance("SHA-256").digest(text.getBytes(StandardCharsets.UTF_8)); } catch(Exception e) { throw new IllegalStateException(e); } }
    boolean authenticated(String header) { String token=header!=null && header.startsWith("Bearer ")?header.substring(7):""; return MessageDigest.isEqual(keyHash,sha(token)); }
    private void handle(HttpExchange x) throws IOException {
        var closer=deadlines.schedule(x::close,config.timeoutSeconds()+5,TimeUnit.SECONDS);
        try {
            if(!authenticated(x.getRequestHeaders().getFirst("Authorization"))) throw new BridgeError(401,"unauthorized","Bearer authentication required");
            String path=x.getRequestURI().getRawPath();
            if(x.getRequestURI().getRawQuery()!=null) throw BridgeError.bad("Query parameters are not supported");
            if(path.equals("/health") && x.getRequestMethod().equals("GET")) {
                JsonObject o=new JsonObject();o.addProperty("healthy",engine.healthy());o.addProperty("version","2");o.addProperty("luckPermsVersion","5.5.15");o.addProperty("mode","trust_realtime");send(x,200,o);return;
            }
            if(!path.equals("/v1/editor/sessions")&&!path.equals("/v1/editor/apply")&&!path.equals("/v1/editor/trust")&&!path.equals("/v1/editor/events")) throw new BridgeError(404,"not_found","Unknown endpoint");
            if(!x.getRequestMethod().equals("POST")) throw new BridgeError(405,"method_not_allowed","POST required");
            String ct=x.getRequestHeaders().getFirst("Content-Type"); if(ct==null || !ct.split(";",2)[0].trim().equalsIgnoreCase("application/json")) throw new BridgeError(415,"unsupported_media_type","JSON required");
            byte[] bytes=x.getRequestBody().readNBytes(1048577); if(bytes.length>1048576) throw new BridgeError(413,"body_too_large","Body exceeds 1 MiB");
            JsonObject body;
            try { body=StrictJson.parse(new String(bytes,StandardCharsets.UTF_8)).getAsJsonObject(); } catch(RuntimeException e) { throw BridgeError.bad("Invalid JSON object"); }
            Future<JsonObject> f=operations.submit(()->switch(path){case "/v1/editor/sessions"->engine.create(body);case "/v1/editor/apply"->engine.apply(body);case "/v1/editor/trust"->engine.trust(body);default->engine.events(body);});
            try { send(x,200,f.get(config.timeoutSeconds(),TimeUnit.SECONDS)); }
            catch(TimeoutException e) {
                // Do not cancel a running official apply or mark it retryable: persistence may continue.
                if(path.endsWith("apply")) { JsonObject o=new JsonObject();o.addProperty("status","unknown");o.addProperty("changes",0);o.addProperty("retryable",false);if(body.has("sessionId")&&body.get("sessionId").isJsonPrimitive())o.add("sessionId",body.get("sessionId"));send(x,200,o); }
                else throw new BridgeError(504,"operation_timeout","Create outcome unknown; do not automatically retry");
            } catch(ExecutionException e) { if(e.getCause() instanceof BridgeError b) throw b;Throwable cause=e.getCause();System.err.println("OBLP worker failure type="+cause.getClass().getName());for(StackTraceElement frame:cause.getStackTrace())System.err.println("  at "+frame);throw new BridgeError(503,cause instanceof LinkageError?"internal_version_incompatible":"backend_unavailable","Official backend operation failed"); }
        } catch(BridgeError e) { JsonObject o=new JsonObject(),err=new JsonObject();err.addProperty("code",e.code);err.addProperty("message",e.getMessage());o.add("error",err);o.addProperty("status","rejected");send(x,e.http,o); }
        catch(LinkageError e) {System.err.println("OBLP bridge linkage failure type="+e.getClass().getName());JsonObject o=new JsonObject(),err=new JsonObject();o.addProperty("status","rejected");err.addProperty("code","internal_version_incompatible");err.addProperty("message","Official internal linkage incompatible");o.add("error",err);send(x,503,o);}
        catch(RejectedExecutionException e) { JsonObject o=new JsonObject(),err=new JsonObject();o.addProperty("status","rejected");err.addProperty("code","bridge_busy");err.addProperty("message","Bridge worker capacity reached");o.add("error",err);send(x,503,o); }
        catch(InterruptedException e) { Thread.currentThread().interrupt(); }
        catch(Throwable e) {System.err.println("OBLP HTTP boundary failure type="+e.getClass().getName());for(StackTraceElement frame:e.getStackTrace())System.err.println("  at "+frame);try {JsonObject o=new JsonObject(),err=new JsonObject();o.addProperty("status","rejected");err.addProperty("code","internal_failure");err.addProperty("message","Bridge internal failure");o.add("error",err);send(x,503,o);}catch(Throwable responseFailure){System.err.println("OBLP HTTP error response failure type="+responseFailure.getClass().getName());for(StackTraceElement frame:responseFailure.getStackTrace())System.err.println("  at "+frame);}}
        finally { closer.cancel(false);x.close(); }
    }
    private static void send(HttpExchange x,int status,JsonObject body) throws IOException {byte[] data=body.toString().getBytes(StandardCharsets.UTF_8);x.getResponseHeaders().set("Content-Type","application/json; charset=utf-8");x.getResponseHeaders().set("Cache-Control","no-store");x.sendResponseHeaders(status,data.length);x.getResponseBody().write(data);}
    public void close() {server.stop(1);requests.shutdownNow();operations.shutdown();deadlines.shutdownNow();engine.close();}
}
