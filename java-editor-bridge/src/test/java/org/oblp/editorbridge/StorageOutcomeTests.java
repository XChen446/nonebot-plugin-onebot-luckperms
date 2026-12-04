package org.oblp.editorbridge;

import com.google.gson.*;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;
import me.lucko.luckperms.common.model.PermissionHolderIdentifier;
import me.lucko.luckperms.common.node.utils.NodeJsonSerializer;
import net.luckperms.api.node.Node;

/** Exercises production post-write confirmation seams with real selected LP Nodes.
 * Local fault injection is not an official permission calculator or storage E2E. */
public final class StorageOutcomeTests {
    static int checks;
    static void check(boolean ok,String label){checks++;if(!ok)throw new AssertionError(label);}
    static Node node(String key){return NodeJsonSerializer.deserializeNode(JsonParser.parseString("{\"key\":\""+key+"\",\"value\":true}").getAsJsonObject());}
    public static void main(String[] args)throws Exception{
        var a=new PermissionHolderIdentifier("group","alpha");var b=new PermissionHolderIdentifier("group","beta");var u=new PermissionHolderIdentifier("group","unchanged");
        Set<Node> old=Set.of(node("test.old")),target=Set.of(node("test.new"));
        Map<PermissionHolderIdentifier,Set<Node>> expected=new LinkedHashMap<>();expected.put(a,target);expected.put(b,target);
        Map<PermissionHolderIdentifier,Set<Node>> baseline=new LinkedHashMap<>();baseline.put(a,old);baseline.put(b,old);baseline.put(u,old);
        Map<PermissionHolderIdentifier,Set<Node>> readback=new HashMap<>();readback.put(a,target);readback.put(b,target);readback.put(u,old);AtomicInteger saves=new AtomicInteger();
        check(OfficialEditorEngine.verifyStorage(expected,baseline,readback::get,k->saves.incrementAndGet(),()->true,4).equals("applied")&&saves.get()==2,"All writes and unchanged holders confirmed");
        readback.put(b,old);check(OfficialEditorEngine.verifyStorage(expected,baseline,readback::get,k->{},()->true,4).equals("partial"),"Confirmed subset not whole success");
        readback.put(a,old);check(OfficialEditorEngine.verifyStorage(expected,baseline,readback::get,k->{},()->true,4).equals("unknown"),"No confirmed writes unknown");
        readback.put(a,target);readback.put(b,target);
        check(OfficialEditorEngine.verifyStorage(expected,baseline,readback::get,k->{if(k.equals(b))throw new IllegalStateException("save failed");},()->true,4).equals("partial"),"Save fault preserves confirmed subset");
        check(OfficialEditorEngine.verifyStorage(expected,baseline,readback::get,k->{throw new IllegalStateException("save failed");},()->true,4).equals("unknown"),"Matching cache without save confirmation is not applied");
        AtomicInteger reads=new AtomicInteger();check(OfficialEditorEngine.verifyStorage(Map.of(a,target),Map.of(a,old),k->reads.incrementAndGet()==1?target:old,k->{},()->true,2).equals("unknown"),"Mismatch after save cannot pass cached pre-read");
        check(OfficialEditorEngine.verifyStorage(expected,baseline,k->{if(k.equals(b))throw new BridgeError(503,"timeout","read timed out");return readback.get(k);},k->{},()->true,4).equals("partial"),"Read timeout retains partial evidence");
        check(OfficialEditorEngine.verifyStorage(expected,baseline,readback::get,k->{},()->false,4).equals("partial"),"Official session incomplete cannot be success");
        readback.put(u,target);check(OfficialEditorEngine.verifyStorage(expected,baseline,readback::get,k->{},()->true,4).equals("partial"),"Unchanged-holder drift cannot be success");readback.put(u,old);
        check(OfficialEditorEngine.verifyStorage(Map.of(),Map.of(u,old),readback::get,k->{throw new AssertionError();},()->true,0).equals("no_changes"),"No-change requires unchanged readback and official completion");
        check(OfficialEditorEngine.verifyStorage(Map.of(),Map.of(u,old),k->{throw new IllegalStateException();},k->{},()->true,0).equals("unknown"),"No-change read failure not success");
        JsonObject applied=OfficialEditorEngine.outcome("Session1","applied",4);AtomicInteger failures=new AtomicInteger();
        OfficialEditorEngine.finishFollowup(applied,()->{throw new LinkageError("followup upload fault");},failures::incrementAndGet);
        check(applied.get("status").getAsString().equals("applied")&&applied.get("followupFailed").getAsBoolean()&&!applied.get("retryable").getAsBoolean()&&failures.get()==1,"Followup fault does not misreport successful persistence as failed/retryable");
        OfficialEditorEngine.finishFollowup(applied,()->{throw new IllegalStateException();},()->{throw new IllegalStateException();});check(applied.get("status").getAsString().equals("applied"),"Cleanup fault cannot erase write evidence");
        // Deterministic in-flight timeout: a timed-out observer must not cancel/claim success.
        BridgeServer.WorkQueue queue=new BridgeServer.WorkQueue(1,1,"oblp-test-readback");CountDownLatch started=new CountDownLatch(1),release=new CountDownLatch(1);
        Future<JsonObject> operation=queue.submit(()->{started.countDown();LifecycleTests.gate(release);return OfficialEditorEngine.outcome("Session1",OfficialEditorEngine.verifyStorage(expected,baseline,readback::get,k->{},()->true,4),4);});LifecycleTests.gate(started);
        JsonObject body=new JsonObject();body.addProperty("sessionId","Session1");
        JsonObject timeout=BridgeServer.awaitOperation(operation,"/v1/editor/apply",body,1,TimeUnit.MILLISECONDS);
        check(timeout.get("status").getAsString().equals("unknown")&&!timeout.get("retryable").getAsBoolean()&&!operation.isDone()&&!operation.isCancelled(),"Real HTTP await boundary reports unknown without cancellation/rollback");
        try{BridgeServer.awaitOperation(operation,"/v1/editor/sessions",body,1,TimeUnit.MILLISECONDS);throw new AssertionError("Expected create timeout");}catch(BridgeError error){check(error.http==504&&error.code.equals("operation_timeout"),"Create timeout never misreports success");}
        release.countDown();check(operation.get(5,TimeUnit.SECONDS).get("status").getAsString().equals("applied"),"Eventual actual readback independently confirms result");queue.stop(null);check(queue.await(5000),"Outcome worker reclaimed");
        System.out.println("PASS "+checks+" storage-outcome fault checks (production confirmation seams + real LP Nodes; not official-storage E2E)");
    }
}
