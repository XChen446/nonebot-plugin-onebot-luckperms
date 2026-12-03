package org.oblp.editorbridge;

final class BridgeError extends RuntimeException {
    final int http;
    final String code;
    BridgeError(int http, String code, String message) { super(message); this.http = http; this.code = code; }
    static BridgeError bad(String message) { return new BridgeError(400, "invalid_request", message); }
}
