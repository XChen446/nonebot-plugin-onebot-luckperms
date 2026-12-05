package org.oblp.editorbridge;

import com.google.gson.JsonObject;
import java.net.ServerSocket;
import java.net.InetAddress;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;

/** Local deterministic production queue/cleanup tests, never public socket E2E. */
public final class LifecycleTests {
    static int checks;
    static void check(boolean ok,String message){checks++;if(!ok)throw new AssertionError(message);}
    static void gate(CountDownLatch latch){try{if(!latch.await(5,TimeUnit.SECONDS))throw new AssertionError("Gate not released");}catch(InterruptedException e){throw new AssertionError("Active work must not be interrupted",e);}}
    static void rejects(Runnable action){try{action.run();throw new AssertionError("Expected admission rejection");}catch(RejectedExecutionException expected){checks++;}}
    static BridgeServer.Engine engine(AtomicInteger closes){return new BridgeServer.Engine(){public JsonObject create(JsonObject b){return b;}public JsonObject apply(JsonObject b){return b;}public void close(){closes.incrementAndGet();}};}
    static void init()throws Exception{
        AtomicInteger allocated=new AtomicInteger(),closes=new AtomicInteger();
        try{EditorBridgeExtension.launch(()->new BridgeServer.Config("127.0.0.1",0,"",1),()->{allocated.incrementAndGet();return engine(closes);});throw new AssertionError("Invalid config accepted");}catch(IllegalArgumentException expected){check(allocated.get()==0,"Config validated before engine allocation");}
        // Hold a local bind, no client requests or public services.
        try(ServerSocket occupied=new ServerSocket(0,1,InetAddress.getByName("127.0.0.1"))){
            try{EditorBridgeExtension.launch(()->new BridgeServer.Config("127.0.0.1",occupied.getLocalPort(),"local-key",1),()->engine(closes));throw new AssertionError("Occupied bind accepted");}catch(java.io.IOException expected){check(closes.get()==1,"Bind failure closes allocated engine once");}
        }
        OfficialEditorEngine official=new OfficialEditorEngine(null);official.close();official.close();
        var f=OfficialEditorEngine.class.getDeclaredField("expiry");f.setAccessible(true);
        check(((ExecutorService)f.get(official)).isTerminated(),"Expiry reclaimed after repeated close");
        try{official.create(new JsonObject());throw new AssertionError("Closed engine admitted create");}catch(BridgeError expected){check(expected.code.equals("engine_closed"),"Closed rejects before touching null backend");}
        OfficialEditorEngine blocked=new OfficialEditorEngine(null);var lockField=OfficialEditorEngine.class.getDeclaredField("applyLock");lockField.setAccessible(true);Object applyLock=lockField.get(blocked);CountDownLatch lockHeld=new CountDownLatch(1),unlock=new CountDownLatch(1);
        Thread holder=new Thread(()->{synchronized(applyLock){lockHeld.countDown();gate(unlock);}},"oblp-test-apply-lock");holder.start();gate(lockHeld);
        long beforeClose=System.nanoTime();blocked.close();check(TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-beforeClose)<2500,"Engine close never waits for active official apply lock");unlock.countDown();holder.join(5000);check(!holder.isAlive(),"Lock fixture reclaimed");
        AtomicInteger serverCloses=new AtomicInteger();BridgeServer server=new BridgeServer(engine(serverCloses),new BridgeServer.Config("127.0.0.1",0,"local-key",1));server.start();server.close();server.close();check(serverCloses.get()==1,"Server close idempotent");
    }
    static void healthFailure()throws Exception{
        ProfileTests.HealthFixture fixture=new ProfileTests.HealthFixture();fixture.running=true;
        fixture.healthFailure=new IllegalStateException("ordinary official health failure");
        OfficialEditorEngine official=new OfficialEditorEngine(fixture.api);
        try{
            check(!official.healthy(),"Ordinary API health failure remains unhealthy without escaping");
            check(fixture.healthCalls==1&&fixture.groupQueries==0&&fixture.groupLoads==0&&fixture.sideEffects==0,"Failed health probe never loads owners/groups, mutates storage or initializes sockets");
            var sessions=OfficialEditorEngine.class.getDeclaredField("sessions");sessions.setAccessible(true);
            check(((java.util.Map<?,?>)sessions.get(official)).isEmpty(),"Failed health creates no editor/realtime session");
            fixture.healthFailure=null;fixture.cachePlugin(official);
            check(official.healthy(),"A later successful official health probe can recover");
            official.close();check(!official.healthy(),"Cached plugin cannot make a closed engine healthy");
            check(fixture.groupQueries==0&&fixture.groupLoads==0&&fixture.sideEffects==0,"Recovery/closed probes preserve public side-effect boundary");
        }finally{official.close();}
    }
    static void operationQueue()throws Exception{
        BridgeServer.WorkQueue q=new BridgeServer.WorkQueue(1,2,"oblp-test-operation");CountDownLatch started=new CountDownLatch(1),release=new CountDownLatch(1);AtomicInteger writes=new AtomicInteger();
        Future<Integer> active=q.submit(()->{started.countDown();gate(release);return writes.incrementAndGet();});gate(started);
        Future<Integer> a=q.submit(writes::incrementAndGet),b=q.submit(writes::incrementAndGet);rejects(()->q.submit(writes::incrementAndGet));
        q.stop(null);q.stop(null);check(a.isCancelled()&&b.isCancelled(),"Queued tasks cancelled");check(!active.isCancelled(),"Running official-write boundary not cancelled");rejects(()->q.submit(writes::incrementAndGet));check(!q.await(1),"Bounded drain reports in-flight unknown");
        release.countDown();check(active.get(5,TimeUnit.SECONDS)==1,"Started work may finish after stop");check(q.await(5000)&&writes.get()==1,"No queued writes after stop; worker reclaimed");
        BridgeServer.WorkQueue self=new BridgeServer.WorkQueue(1,1,"oblp-test-self");Future<Boolean> closed=self.submit(()->{self.stop(null);return self.await(5000);});check(!closed.get(1,TimeUnit.SECONDS),"Worker never joins itself");check(self.await(5000),"Self-close worker reclaimed");
    }
    static void serverInFlight()throws Exception{
        AtomicInteger writes=new AtomicInteger(),closes=new AtomicInteger();CountDownLatch started=new CountDownLatch(4),release=new CountDownLatch(1);
        BridgeServer.Engine engine=new BridgeServer.Engine(){public JsonObject create(JsonObject body){return apply(body);}public JsonObject apply(JsonObject body){started.countDown();gate(release);writes.incrementAndGet();return OfficialEditorEngine.outcome("Session1","applied",1);}public void close(){closes.incrementAndGet();}};
        BridgeServer server=new BridgeServer(engine,new BridgeServer.Config("127.0.0.1",0,"local-key",1));server.start();
        java.util.List<Future<JsonObject>> active=new java.util.ArrayList<>(),pending=new java.util.ArrayList<>();
        try{
            for(int i=0;i<4;i++)active.add(server.submitOperation("/v1/editor/apply",new JsonObject()));gate(started);
            for(int i=0;i<16;i++)pending.add(server.submitOperation("/v1/editor/apply",new JsonObject()));rejects(()->server.submitOperation("/v1/editor/apply",new JsonObject()));
            long before=System.nanoTime();server.close();check(TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-before)<3500,"Actual server close is bounded while writes blocked");server.close();
            check(closes.get()==1&&!server.operationsTerminated(),"Engine closed once; in-flight drain remains honestly unknown");for(Future<?> f:pending)check(f.isCancelled(),"Server cancels pending operation");for(Future<?> f:active)check(!f.isCancelled(),"Server does not interrupt started official-write boundary");rejects(()->server.submitOperation("/v1/editor/apply",new JsonObject()));
            release.countDown();for(Future<JsonObject> f:active)check(f.get(5,TimeUnit.SECONDS).get("status").getAsString().equals("applied"),"Started operation result still observable after close");
            var field=BridgeServer.class.getDeclaredField("operations");field.setAccessible(true);check(((BridgeServer.WorkQueue)field.get(server)).await(5000)&&writes.get()==4,"Server worker reclaimed, no pending writes");
            for(String name:java.util.List.of("requests","deadlines")){var resource=BridgeServer.class.getDeclaredField(name);resource.setAccessible(true);check(((ExecutorService)resource.get(server)).isTerminated(),"Server "+name+" reclaimed");}
        }finally{release.countDown();server.close();}
    }
    static RealtimeEditor.Boundary boundary(AtomicInteger closed,boolean failClose){return new RealtimeEditor.Boundary(){public boolean valid(){return true;}public String currentCode(){return "Session1";}public void hello(String n,String b){}public void connected(){}public void change(String c){}public void rejected(){}public void closed(){closed.incrementAndGet();if(failClose)throw new IllegalStateException("closed observer failure");}};}
    static void realtime()throws Exception{
        AtomicInteger cleanup=new AtomicInteger(),closed=new AtomicInteger(),sideEffects=new AtomicInteger();Object lock=new Object();CountDownLatch started=new CountDownLatch(1),release=new CountDownLatch(1);
        RealtimeEditor realtime=new RealtimeEditor(lock,boundary(closed,false),cleanup::incrementAndGet);
        realtime.enqueue(()->{started.countDown();gate(release);sideEffects.incrementAndGet();});gate(started);
        for(int i=0;i<64;i++)realtime.enqueue(sideEffects::incrementAndGet);
        long before=System.nanoTime();realtime.enqueue(sideEffects::incrementAndGet);check(TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-before)<2500,"Queue-full close bounded despite active shared lock");
        check(realtime.isClosed(),"Queue full stops admission");release.countDown();check(realtime.awaitClosed(5000),"Realtime queue reclaimed");realtime.close();check(cleanup.get()==1&&closed.get()==1&&sideEffects.get()==1,"Repeated close cleans once and discards queued frames");
        AtomicInteger selfClosed=new AtomicInteger();RealtimeEditor self=new RealtimeEditor(new Object(),boundary(selfClosed,true),()->{throw new IllegalStateException("socket cleanup fault");});CountDownLatch finished=new CountDownLatch(1);
        self.enqueue(()->{self.close();finished.countDown();});gate(finished);check(self.awaitClosed(5000)&&selfClosed.get()==1,"Self-close and cleanup observer faults do not leak worker");
    }
    public static void main(String[] args)throws Exception{init();healthFailure();operationQueue();serverInFlight();realtime();System.out.println("PASS "+checks+" deterministic lifecycle checks (real queues/init boundaries; no public socket/storage E2E)");}
}
