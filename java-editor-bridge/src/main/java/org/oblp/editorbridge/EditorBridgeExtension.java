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
        if (!"5.5.15".equals(api.getPluginMetadata().getVersion()))
            throw new IllegalStateException("OBLP bridge requires LuckPerms internal version 5.5.15; refusing to load");
        // Extensions load before initial storage groups. Resolve the internal handle lazily on requests.
        try { server = new BridgeServer(new OfficialEditorEngine(api), BridgeServer.Config.environment()); server.start(); }
        catch (Exception e) { throw new IllegalStateException("OBLP editor bridge failed to start (configuration/bind/internal compatibility)", e); }
    }
    @Override public void unload() { if (server != null) server.close(); }
}
