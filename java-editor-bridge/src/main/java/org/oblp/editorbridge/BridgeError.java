package org.oblp.editorbridge;

import com.google.gson.*;
import java.util.Set;

/** Controlled diagnostics only. Never serializes exception messages or payloads. */
final class BridgeError extends RuntimeException {
    final int http;
    final String code;
    final String phase;
    final boolean writeAttempted;
    static final class Execution {
        boolean attempted;
        String phase;
        Execution(String route){this.phase=route;}
    }
    private static final ThreadLocal<Execution> execution=new ThreadLocal<>();
    static void begin(String route){execution.set(new Execution(route));}
    static void end(){execution.remove();}
    static void writing(){Execution e=execution.get();if(e!=null)e.attempted=true;}
    static void verifying(){Execution e=execution.get();if(e!=null)e.phase="verify";}
    BridgeError(int http,String code,String message){this(http,code,message,null,false);}
    private BridgeError(int http,String code,String message,String phase,boolean attempted){super(message);this.http=http;this.code=code;this.phase=phase;this.writeAttempted=attempted;}
    BridgeError classified(String route){
        if(phase!=null)return this;
        Execution e=execution.get();
        boolean initialization=Set.of("unauthorized","invalid_request","body_too_large","method_not_allowed","unsupported_media_type","not_found","bridge_busy","bridge_closed","operation_cancelled").contains(code);
        boolean attempted=e!=null&&e.attempted;
        return new BridgeError(http,code,"Controlled bridge failure",initialization?"initialize":e!=null?e.phase:route,attempted);
    }
    static BridgeError timeout(String route){return new BridgeError(504,"operation_timeout","Observation timeout",route,!route.equals("events"));}
    static BridgeError bad(String message){return new BridgeError(400,"invalid_request",message);}
    static JsonObject fault(String code,String phase){JsonObject o=new JsonObject();o.addProperty("code",code);o.addProperty("phase",phase);return o;}
    static JsonObject reason(Throwable failure,String phase){
        String code=failure instanceof BridgeError b?b.code:failure instanceof LinkageError?"internal_version_incompatible":"internal_failure";
        Set<String> allowed=phase.equals("followup")?Set.of("permission_denied","argument_permission_denied","bytebin_unavailable","session_limit","engine_closed","backend_unavailable","internal_failure","internal_version_incompatible"):
            Set.of("backend_unavailable","internal_failure","internal_version_incompatible","snapshot_conflict","holder_missing");
        return fault(allowed.contains(code)?code:"internal_failure",phase);
    }
    static void secondary(JsonObject object,JsonObject reason){JsonArray a=object.has("secondary")?object.getAsJsonArray("secondary"):new JsonArray();if(a.size()<8)a.add(reason);object.add("secondary",a);}
    static void diagnostic(String category,String phase){System.err.println("OBLP fault category="+category+" phase="+phase+" source=java");}
}
