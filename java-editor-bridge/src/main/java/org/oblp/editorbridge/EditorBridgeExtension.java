package org.oblp.editorbridge;

import net.luckperms.api.LuckPerms;
import net.luckperms.api.extension.Extension;
import me.lucko.luckperms.common.api.implementation.ApiGroup;

/** Loaded only by the official LuckPerms extension loader. No reflection or console sender. */
public final class EditorBridgeExtension implements Extension {
    private final LuckPerms api;
    private BridgeServer server;
    public EditorBridgeExtension(LuckPerms api) { this.api = api; }
    @Override public void load() {
        LpProfile.requireVersion(api.getPluginMetadata().getVersion());
        // Extensions load before initial storage groups. Resolve the internal handle lazily on requests.
        try { server = launch(BridgeServer.Config::environment, () -> new OfficialEditorEngine(api)); }
        catch (Exception | LinkageError e) { throw new IllegalStateException("OBLP editor bridge failed to start (configuration/bind/internal compatibility)", e); }
    }
    // Configuration is validated before allocating any engine scheduler. No HTTP test/debug route.
    static BridgeServer launch(java.util.function.Supplier<BridgeServer.Config> config,
                               java.util.function.Supplier<BridgeServer.Engine> engine) throws Exception {
        BridgeServer.Config validated = config.get();
        BridgeServer candidate = new BridgeServer(engine.get(), validated);
        try { candidate.start(); return candidate; }
        catch (RuntimeException | LinkageError failure) { candidate.close(); throw failure; }
    }
    @Override public void unload() { if (server != null) server.close(); }
}
