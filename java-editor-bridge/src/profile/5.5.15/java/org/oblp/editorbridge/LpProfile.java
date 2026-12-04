package org.oblp.editorbridge;

import java.io.IOException;
import me.lucko.luckperms.common.http.BytesocksClient;
import me.lucko.luckperms.common.http.UnsuccessfulRequestException;
import me.lucko.luckperms.lib.okhttp3.OkHttpClient;
import me.lucko.luckperms.lib.okhttp3.WebSocketListener;

/** Compile exactly one profile against exactly one official internal Jar. */
final class LpProfile {
    static final String VERSION="5.5.15", ID="lp-5.5.15";
    static void requireVersion(String actual) {
        if(!VERSION.equals(actual))throw new IllegalStateException("OBLP bridge profile "+ID+" requires exact LuckPerms "+VERSION+"; actual="+actual+"; refusing to load");
    }
    interface SocketFactory { BytesocksClient.Socket create(WebSocketListener listener) throws IOException,UnsuccessfulRequestException; }
    static BytesocksClient transport(SocketFactory factory) {
        // No traffic uses this URL: createSocket delegates only to the official plugin client.
        return new BytesocksClient(new OkHttpClient(),"https://unused.invalid",false,"oblp-bridge") {
            @Override public BytesocksClient.Socket createSocket(WebSocketListener listener) throws IOException,UnsuccessfulRequestException { return factory.create(listener); }
        };
    }
}
