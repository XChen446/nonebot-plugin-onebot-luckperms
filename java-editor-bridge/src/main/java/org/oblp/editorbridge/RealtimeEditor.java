package org.oblp.editorbridge;

import com.google.gson.*;
import me.lucko.luckperms.common.http.*;
import me.lucko.luckperms.common.plugin.LuckPermsPlugin;
import me.lucko.luckperms.common.sender.Sender;
import me.lucko.luckperms.common.webeditor.*;
import me.lucko.luckperms.common.webeditor.socket.*;
import me.lucko.luckperms.common.webeditor.socket.listener.WebEditorSocketListener;
import me.lucko.luckperms.lib.okhttp3.*;
import net.kyori.adventure.text.*;
import java.io.IOException;
import java.security.PublicKey;
import java.util.concurrent.*;
import java.util.function.*;

/** Transport decoration only: never invokes the official unrestricted change handler. */
final class RealtimeEditor implements AutoCloseable {
    interface Boundary {
        boolean valid();
        String currentCode();
        void hello(String nonce,String browser);
        void connected();
        void change(String code);
        void rejected();
        void closed();
        default void failed(Throwable failure){BridgeError.diagnostic("internal","events");rejected();}
        default void cleanupFailed(){BridgeError.diagnostic("internal","cleanup");}
    }
    private final Object lock;
    private final Boundary boundary;
    private final BridgeServer.WorkQueue queue;
    private final Runnable socketCleanup;
    private final java.util.concurrent.atomic.AtomicBoolean closing=new java.util.concurrent.atomic.AtomicBoolean();
    private volatile boolean closed;
    private WebEditorSocketListener listener;
    private final WebEditorSocket socket;
    record AttemptPin(String generation,PublicKey key) {}
    private final java.util.Map<String,AttemptPin> attemptPins=new java.util.HashMap<>();
    static void pinAttempt(java.util.Map<String,AttemptPin> pins,String nonce,String generation,PublicKey key){AttemptPin prior=pins.get(nonce);if(prior!=null){if(!prior.generation().equals(generation))throw new BridgeError(403,"nonce_generation_mismatch","Nonce belongs to old generation");if(!java.util.Arrays.equals(prior.key().getEncoded(),key.getEncoded()))throw new BridgeError(403,"nonce_key_mismatch","Nonce already pins another key");return;}if(pins.size()>=64)throw new BridgeError(400,"attempt_limit","Too many attempted connections");pins.put(nonce,new AttemptPin(generation,key));}
    private String candidateNonce,candidateBrowser;
    private boolean candidateMessage;
    RealtimeEditor(LuckPermsPlugin plugin,Sender sender,WebEditorRequest request,Object lock,Boundary boundary) {
        this.lock=lock;this.boundary=boundary;
        queue=new BridgeServer.WorkQueue(1,64,"oblp-editor-socket");
        socket=new WebEditorSocket(plugin,sender,new WebEditorSession(request,plugin,sender,"lp"));
        socketCleanup=()->closeInitialized(socket.getSocket()!=null,socket::close,boundary::closed,boundary::cleanupFailed);
    }
    // Local queue/cleanup fixture only, not a socket or permission engine substitute.
    RealtimeEditor(Object lock,Boundary boundary,Runnable cleanup){
        this.lock=lock;this.boundary=boundary;socket=null;queue=new BridgeServer.WorkQueue(1,64,"oblp-editor-socket");
        socketCleanup=()->closeInitialized(true,cleanup,boundary::closed,boundary::cleanupFailed);
    }
    void initialize(LuckPermsPlugin plugin) throws IOException,UnsuccessfulRequestException {
        // This unused superclass client supplies no alternate network path or synthetic types.
        socket.initialize(LpProfile.transport(original -> {
                if(!(original instanceof WebEditorSocketListener official))throw new IllegalStateException("Unexpected official listener");
                listener=official;
                return plugin.getBytesocks().createSocket(new WebSocketListener() {
                    @Override public void onOpen(WebSocket ws,Response response){official.onOpen(ws,response);}
                    @Override public void onMessage(WebSocket ws,String frame){enqueue(()->receive(frame));}
                    @Override public void onFailure(WebSocket ws,Throwable failure,Response response){BridgeError.diagnostic("transport","events");official.connectFuture().completeExceptionally(new IOException("Socket connect failed"));enqueue(()->close());}
                    @Override public void onClosing(WebSocket ws,int code,String reason){System.err.println("OBLP socket transport closing code="+code);enqueue(()->close());}
                    @Override public void onClosed(WebSocket ws,int code,String reason){System.err.println("OBLP socket transport closed code="+code);enqueue(()->close());}
                });
        }));
        socket.waitForConnect(5,TimeUnit.SECONDS);
    }
    void enqueue(Runnable work) {
        if(closed)return;
        try{queue.submit(()->{synchronized(lock){if(closed)return null;if(!boundary.valid()){System.err.println("OBLP socket boundary closed reason=inactive_generation");close();return null;}try{work.run();}catch(RuntimeException|LinkageError e){BridgeError.diagnostic("internal","events");try{boundary.failed(e);}finally{close();}}}return null;});}
        catch(RejectedExecutionException e){close();}
    }
    static String text(JsonObject o,String key,int max) {
        if(!o.has(key)||!o.get(key).isJsonPrimitive()||!o.get(key).getAsJsonPrimitive().isString())throw new BridgeError(400,"socket_field_type_"+key,"Invalid socket field");
        String s=o.get(key).getAsString();if(s.isEmpty()||s.length()>max)throw new BridgeError(400,"socket_field_length_"+key,"Invalid socket field length");return s;
    }
    static String safeFields(JsonObject o){java.util.Set<String> allowed=java.util.Set.of("type","nonce","sessionId","browser","publicKey","msg","signature","code","protocolVersion","state","time","ok");return o.keySet().stream().map(k->allowed.contains(k)?k:"other").sorted().limit(16).toList().toString();}
    static void socketFields(JsonObject o,String phase,String... allowed){try{OfficialEditorEngine.fields(o,allowed);}catch(BridgeError e){System.err.println("OBLP socket schema phase="+phase+" fields="+safeFields(o));throw new BridgeError(400,"socket_schema_"+phase,"Unexpected socket fields");}}
    static JsonObject verifiedFrame(String frame,PublicKey key,String current) {
        if(frame.length()>1048576)throw BridgeError.bad("Socket frame exceeds limit");
        JsonObject outer=StrictJson.parse(frame).getAsJsonObject();socketFields(outer,"outer","msg","signature");
        String raw=text(outer,"msg",1048576),signature=text(outer,"signature",8192);
        JsonObject message=StrictJson.parse(raw).getAsJsonObject();String type=text(message,"type",64);
        if(SocketMessageType.HELLO.id.equals(type)){
            if(!current.equals(text(message,"sessionId",128)))throw new BridgeError(403,"socket_session_mismatch","HELLO does not bind current generation");
        }else if(key==null||!SignatureAlgorithm.INSTANCE.verify(key,raw,signature))throw new BridgeError(403,"invalid_signature","Socket signature rejected");
        return message;
    }
    private void receive(String frame) {
        if(listener.shouldIgnoreMessages()){System.err.println("OBLP socket boundary closed reason=official_sender_invalid");close();return;}
        JsonObject message=verifiedFrame(frame,socket.getRemotePublicKey(),boundary.currentCode());
        SocketMessageType type=SocketMessageType.getById(text(message,"type",64));
        if(type==null)throw BridgeError.bad("Unknown socket type");
        switch(type){
            case HELLO -> {
                socketFields(message,"hello","type","nonce","sessionId","browser","publicKey");
                try{candidateNonce=OfficialEditorEngine.trustNonce(message);}catch(BridgeError e){throw new BridgeError(400,"socket_nonce_grammar","Invalid socket nonce");}candidateBrowser=cleanBrowser(text(message,"browser",1024));candidateMessage=false;
                try {
                    // Pin decoded key BEFORE official HandlerHello may replace its attempted nonce entry.
                    PublicKey proposedKey=SignatureAlgorithm.INSTANCE.parsePublicKey(text(message,"publicKey",8192));
                    pinAttempt(attemptPins,candidateNonce,boundary.currentCode(),proposedKey);
                    listener.helloHandler().handle(message);
                    // Official Sender message is emitted BEFORE attemptedConnections.put. Confirm only after handler returns.
                    if(candidateMessage&&attempted(candidateNonce)!=null)boundary.hello(candidateNonce,candidateBrowser);
                } finally {candidateNonce=null;candidateBrowser=null;candidateMessage=false;}
            }
            case CONNECTED -> {listener.connectedHandler().handle(message);boundary.connected();}
            case PING -> listener.pingHandler().handle(message);
            case CHANGE_REQUEST -> {socketFields(message,"change_request","type","code");String code=OfficialEditorEngine.opaque(message,"code");
                // Signed receipt only: signature/current generation and bounded serial queue were checked.
                // This is NOT an authorization or persistence success; boundary.change performs every final check.
                socket.send(SocketMessageType.CHANGE_RESPONSE.builder().add("state","accepted").toJson());boundary.change(code);}
            default -> throw BridgeError.bad("Unsupported incoming socket type");
        }
    }
    // Components are never dispatched as commands, click actions, or arbitrary translated events.
    void senderMessage(Component component) {
        if(candidateNonce!=null&&containsText(component,candidateNonce))candidateMessage=true;
    }
    static boolean containsText(Component c,String nonce) {
        if(c instanceof TextComponent t&&t.content().contains(nonce))return true;
        if(c instanceof TranslatableComponent t)for(Component arg:t.args())if(containsText(arg,nonce))return true;
        for(Component child:c.children())if(containsText(child,nonce))return true;
        return false;
    }
    static String cleanBrowser(String browser){return browser.replaceAll("[\\p{Cc}\\p{Cf}]","").substring(0,Math.min(160,browser.replaceAll("[\\p{Cc}\\p{Cf}]","").length()));}
    PublicKey attempted(String nonce){AttemptPin pin=attemptPins.get(nonce);if(listener==null||pin==null||!boundary.currentCode().equals(pin.generation()))return null;PublicKey official=listener.helloHandler().getAttemptedConnection(nonce);return official!=null&&java.util.Arrays.equals(official.getEncoded(),pin.key().getEncoded())?official:null;}
    boolean trust(String nonce){return socket.trustConnection(nonce);}
    PublicKey remoteKey(){return socket.getRemotePublicKey();}
    void append(WebEditorRequest request){socket.appendDetailToRequest(request);}
    void applied(String newCode){socket.send(SocketMessageType.CHANGE_RESPONSE.builder().add("state","applied").add("newSessionCode",newCode).toJson());}
    boolean isClosed(){return closed||(socket!=null&&socket.isClosed());}
    boolean awaitClosed(long millis){return queue.await(millis);}
    boolean queueTerminated(){return queue.terminated();}
    static void closeInitialized(boolean initialized,Runnable closeSocket,Runnable notifyClosed){closeInitialized(initialized,closeSocket,notifyClosed,()->BridgeError.diagnostic("internal","cleanup"));}
    static void closeInitialized(boolean initialized,Runnable closeSocket,Runnable notifyClosed,Runnable failed){
        try{if(initialized)closeSocket.run();}catch(RuntimeException|LinkageError failure){failed.run();}
        finally{try{notifyClosed.run();}catch(RuntimeException|LinkageError failure){BridgeError.diagnostic("internal","close");}}
    }
    void stopAdmission(){if(closing.compareAndSet(false,true)){closed=true;queue.stop(()->{synchronized(lock){attemptPins.clear();socketCleanup.run();}});}}
    @Override public void close(){
        stopAdmission();
        // Cleanup follows the active frame. Never join ourselves or a worker waiting for our lock.
        if(!Thread.holdsLock(lock))queue.await(1000);
    }
}
