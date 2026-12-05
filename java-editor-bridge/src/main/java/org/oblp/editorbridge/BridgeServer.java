package org.oblp.editorbridge;

import com.google.gson.*;
import com.sun.net.httpserver.*;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.concurrent.*;
import java.io.*;

final class BridgeServer implements AutoCloseable {
    interface Engine { JsonObject create(JsonObject body); JsonObject apply(JsonObject body); default JsonObject trust(JsonObject body){throw new BridgeError(503,"unsupported","Trust unavailable");} default JsonObject events(JsonObject body){throw new BridgeError(503,"unsupported","Events unavailable");} default String luckPermsVersion(){return "unknown";} default String profile(){return LpProfile.ID;} default boolean healthy(){return true;} default void close(){} }
    record Config(String listen, int port, String key, int timeoutSeconds) {
        Config { if(listen==null||listen.isBlank())throw new IllegalArgumentException("Bridge listen address is required"); if (key == null || key.isBlank()) throw new IllegalArgumentException("OBLP_EDITOR_BRIDGE_KEY is required"); if(port < 0 || port > 65535 || timeoutSeconds < 1 || timeoutSeconds > 120) throw new IllegalArgumentException("Invalid bridge bounds"); }
        static Config environment() { return new Config(env("OBLP_EDITOR_BRIDGE_LISTEN", "127.0.0.1"), Integer.parseInt(env("OBLP_EDITOR_BRIDGE_PORT", "8081")), System.getenv("OBLP_EDITOR_BRIDGE_KEY"), Integer.parseInt(env("OBLP_EDITOR_BRIDGE_TIMEOUT", "30"))); }
        static String env(String key,String fallback) { var v=System.getenv(key); return v==null?fallback:v; }
    }
    private final Engine engine;
    private final Config config;
    private final HttpServer server;
    private final ExecutorService requests = new ThreadPoolExecutor(4,4,0,TimeUnit.SECONDS,new ArrayBlockingQueue<>(32),new ThreadPoolExecutor.AbortPolicy());
    private final WorkQueue operations = new WorkQueue(4,16,"oblp-editor-operation");
    private final java.util.concurrent.atomic.AtomicBoolean closed = new java.util.concurrent.atomic.AtomicBoolean();
    /** Admission and start share one gate. Only not-yet-started work is cancelled. */
    static final class WorkQueue {
        private final Object gate=new Object();
        private final ThreadLocal<Boolean> worker=ThreadLocal.withInitial(()->false);
        private boolean accepting=true;
        private final java.util.Set<Future<?>> pending=new java.util.HashSet<>();
        final ThreadPoolExecutor executor;
        WorkQueue(int threads,int capacity,String name){executor=new ThreadPoolExecutor(threads,threads,0,TimeUnit.SECONDS,new ArrayBlockingQueue<>(capacity),r->{Thread t=new Thread(()->{worker.set(true);try{r.run();}finally{worker.remove();}},name);t.setDaemon(true);return t;},new ThreadPoolExecutor.AbortPolicy());}
        <T> Future<T> submit(Callable<T> work){
            FutureTask<T> task=new FutureTask<>(work){@Override public void run(){synchronized(gate){pending.remove(this);if(!accepting){cancel(false);return;}}super.run();}};
            synchronized(gate){if(!accepting)throw new RejectedExecutionException("Bridge closed");pending.add(task);try{executor.execute(task);}catch(RejectedExecutionException e){pending.remove(task);throw e;}}return task;
        }
        void stop(Runnable cleanup){synchronized(gate){if(!accepting)return;accepting=false;for(Future<?> f:pending)f.cancel(false);pending.clear();executor.getQueue().clear();if(cleanup!=null)executor.execute(cleanup);executor.shutdown();}}
        boolean await(long millis){if(worker.get())return executor.isTerminated();try{return executor.awaitTermination(millis,TimeUnit.MILLISECONDS);}catch(InterruptedException e){Thread.currentThread().interrupt();return false;}}
        boolean terminated(){return executor.isTerminated();}
    }
    private final ScheduledExecutorService deadlines = Executors.newSingleThreadScheduledExecutor();
    private final byte[] keyHash;
    BridgeServer(Engine engine,Config config) throws Exception {
        this.engine=engine; this.config=config; keyHash=sha(config.key());
        // JDK server request/response deadlines are global properties, set before creation.
        System.setProperty("sun.net.httpserver.maxReqTime",Integer.toString(config.timeoutSeconds()));
        System.setProperty("sun.net.httpserver.maxRspTime",Integer.toString(config.timeoutSeconds()+5));
        HttpServer candidate=null;
        try {candidate=HttpServer.create(new InetSocketAddress(config.listen(),config.port()),32);
            candidate.createContext("/",this::handle);candidate.setExecutor(requests);server=candidate;
        } catch(Exception | LinkageError failure) {if(candidate!=null)candidate.stop(0);requests.shutdownNow();operations.stop(null);deadlines.shutdownNow();engine.close();throw failure;}
    }
    void start() { if(closed.get())throw new IllegalStateException("Bridge closed");server.start(); }
    int port() { return server.getAddress().getPort(); }
    static byte[] sha(String text) { try { return MessageDigest.getInstance("SHA-256").digest(text.getBytes(StandardCharsets.UTF_8)); } catch(Exception e) { throw new IllegalStateException(e); } }
    boolean authenticated(String header) { String token=header!=null && header.startsWith("Bearer ")?header.substring(7):""; return MessageDigest.isEqual(keyHash,sha(token)); }
    private void handle(HttpExchange x) throws IOException {
        ScheduledFuture<?> closer=null;
        String route=route(x.getRequestURI().getRawPath());
        try {
            closer=deadlines.schedule(x::close,config.timeoutSeconds()+5,TimeUnit.SECONDS);
            if(closed.get())throw new BridgeError(503,"bridge_closed","Bridge closed");
            if(!authenticated(x.getRequestHeaders().getFirst("Authorization"))) throw new BridgeError(401,"unauthorized","Bearer authentication required");
            String path=x.getRequestURI().getRawPath();
            if(x.getRequestURI().getRawQuery()!=null) throw BridgeError.bad("Query parameters are not supported");
            if(path.equals("/health") && x.getRequestMethod().equals("GET")) {
                JsonObject o=new JsonObject();o.addProperty("healthy",engine.healthy());o.addProperty("version","2");o.addProperty("luckPermsVersion",engine.luckPermsVersion());o.addProperty("profile",engine.profile());o.addProperty("mode","trust_realtime");send(x,200,o);return;
            }
            if(!path.equals("/v1/editor/sessions")&&!path.equals("/v1/editor/apply")&&!path.equals("/v1/editor/trust")&&!path.equals("/v1/editor/events")) throw new BridgeError(404,"not_found","Unknown endpoint");
            if(!x.getRequestMethod().equals("POST")) throw new BridgeError(405,"method_not_allowed","POST required");
            String ct=x.getRequestHeaders().getFirst("Content-Type"); if(ct==null || !ct.split(";",2)[0].trim().equalsIgnoreCase("application/json")) throw new BridgeError(415,"unsupported_media_type","JSON required");
            byte[] bytes=x.getRequestBody().readNBytes(1048577); if(bytes.length>1048576) throw new BridgeError(413,"body_too_large","Body exceeds 1 MiB");
            JsonObject body;
            try { body=StrictJson.parse(new String(bytes,StandardCharsets.UTF_8)).getAsJsonObject(); } catch(RuntimeException e) { throw BridgeError.bad("Invalid JSON object"); }
            Future<JsonObject> f=submitOperation(path,body);
            try { send(x,200,awaitOperation(f,path,body,config.timeoutSeconds(),TimeUnit.SECONDS)); }
            catch(CancellationException e) {throw new BridgeError(503,"operation_cancelled","Not started");}
            catch(ExecutionException e) {if(e.getCause() instanceof BridgeError b)throw b;throw new BridgeError(503,"internal_failure","Worker failed").classified(route);}
        } catch(BridgeError e) {sendError(x,e.classified(route),route);}
        catch(RejectedExecutionException e) {sendError(x,new BridgeError(503,"bridge_busy","Capacity").classified(route),route);}
        catch(InterruptedException e) {Thread.currentThread().interrupt();BridgeError.diagnostic("unavailable",route);}
        catch(Throwable e) {BridgeError.diagnostic("internal",route);try{sendError(x,new BridgeError(503,"internal_failure","Boundary failure").classified(route),route);}catch(Throwable ignored){BridgeError.diagnostic("transport","send");}}
        finally { if(closer!=null)closer.cancel(false);x.close(); }
    }
    static String route(String path){return switch(path){case "/health"->"health";case "/v1/editor/sessions"->"open";case "/v1/editor/apply"->"apply";case "/v1/editor/trust"->"trust";case "/v1/editor/events"->"events";default->"initialize";};}
    static void sendError(HttpExchange x,BridgeError error,String route)throws IOException{
        JsonObject out=new JsonObject(),fault=BridgeError.fault(error.code,error.phase,error.retryAfterSeconds);out.addProperty("status","rejected");out.add("error",fault);
        boolean write=java.util.Set.of("open","apply","trust").contains(route);
        out.addProperty("outcome",write?(error.writeAttempted?"unknown":"rejected"):"not_started");out.addProperty("writeAttempted",write&&error.writeAttempted);
        if(error.retryAfterSeconds!=null)x.getResponseHeaders().set("Retry-After",Long.toString(Math.max(0,error.retryAfterSeconds)));
        send(x,error.http,out);
    }
    Future<JsonObject> submitOperation(String path,JsonObject body){return operations.submit(()->{
        String route=route(path);BridgeError.begin(route);
        // Any public retry must fit this observation window; it is never extended.
        RateLimit.enter(TimeUnit.SECONDS.toMillis(config.timeoutSeconds()));
        try{return switch(path){case "/v1/editor/sessions"->engine.create(body);case "/v1/editor/apply"->engine.apply(body);case "/v1/editor/trust"->engine.trust(body);case "/v1/editor/events"->engine.events(body);default->throw new BridgeError(404,"not_found","Unknown endpoint");};}
        catch(BridgeError error){throw error.classified(route);}
        catch(RuntimeException|LinkageError error){throw new BridgeError(503,error instanceof LinkageError?"internal_version_incompatible":"internal_failure","Worker failed").classified(route);}
        finally{BridgeError.end();RateLimit.exit();}
    });}
    boolean operationsTerminated(){return operations.terminated();}
    static JsonObject awaitOperation(Future<JsonObject> future,String path,JsonObject body,long timeout,TimeUnit unit) throws InterruptedException,ExecutionException {
        try{return future.get(timeout,unit);}catch(TimeoutException e){
            // Observation timeout cannot roll back or cancel an already-started official write.
            if(!path.endsWith("apply"))throw BridgeError.timeout(route(path));
            JsonObject out=OfficialEditorEngine.outcome("","unknown",0);out.add("fault",BridgeError.fault("operation_timeout","apply"));out.remove("sessionId");if(body.has("sessionId")&&body.get("sessionId").isJsonPrimitive())out.add("sessionId",body.get("sessionId"));return out;
        }
    }
    private static void send(HttpExchange x,int status,JsonObject body) throws IOException {byte[] data=body.toString().getBytes(StandardCharsets.UTF_8);x.getResponseHeaders().set("Content-Type","application/json; charset=utf-8");x.getResponseHeaders().set("Cache-Control","no-store");x.sendResponseHeaders(status,data.length);x.getResponseBody().write(data);}
    public void close() {
        if(!closed.compareAndSet(false,true))return;
        operations.stop(null); // Cancel queued work before draining HTTP handlers.
        server.stop(0);requests.shutdownNow();deadlines.shutdownNow();
        engine.close(); // Invalidates engine admission without waiting on the apply lock.
        if(!operations.await(1000))System.err.println("OBLP shutdown: in-flight operation outcome unknown; official writes may still finish");
        awaitExecutor(requests,1000);awaitExecutor(deadlines,1000);
    }
    static boolean awaitExecutor(ExecutorService executor,long millis){try{return executor.awaitTermination(millis,TimeUnit.MILLISECONDS);}catch(InterruptedException e){Thread.currentThread().interrupt();return false;}}
}
