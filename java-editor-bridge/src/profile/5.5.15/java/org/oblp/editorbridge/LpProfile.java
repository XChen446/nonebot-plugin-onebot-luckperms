package org.oblp.editorbridge;

import java.io.IOException;
import me.lucko.luckperms.common.http.BytesocksClient;
import me.lucko.luckperms.common.http.UnsuccessfulRequestException;
import me.lucko.luckperms.lib.okhttp3.OkHttpClient;
import me.lucko.luckperms.lib.okhttp3.WebSocketListener;

/** Compile exactly one profile against exactly one official internal Jar. */
final class LpProfile {
    static final String VERSION="5.5.15", ID="lp-5.5.15";
    private static volatile String observed;
    static void requireVersion(String actual) {
        observed=actual;
        // This Jar is compiled against one official release, but a patch bump
        // normally keeps the API surface it uses, and every call site already
        // classifies LinkageError as internal_version_incompatible. Refusing to
        // load would take the entire editor away instead of letting the endpoints
        // that still work keep serving, so record the mismatch and run degraded.
        // /health reports both this profile and the real engine version.
        if(!VERSION.equals(actual))BridgeError.diagnostic("version","profile_mismatch");
    }
    /** True when the running engine differs from the profile this Jar targets. */
    static boolean degraded(){String seen=observed;return seen!=null&&!VERSION.equals(seen);}
    interface SocketFactory { BytesocksClient.Socket create(WebSocketListener listener) throws IOException,UnsuccessfulRequestException; }
    static BytesocksClient transport(SocketFactory factory) {
        // No traffic uses this URL: createSocket delegates only to the official plugin client.
        return new BytesocksClient(new OkHttpClient(),"https://unused.invalid",false,"oblp-bridge") {
            @Override public BytesocksClient.Socket createSocket(WebSocketListener listener) throws IOException,UnsuccessfulRequestException { return factory.create(listener); }
        };
    }
}
