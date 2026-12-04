"""NoneBot/OneBot integration for the official LuckPerms REST backend."""
from nonebot import get_driver, get_plugin_config, require as require_plugin
from nonebot.log import logger
from nonebot.plugin import PluginMetadata

require_plugin("nonebot_plugin_localstore")
import nonebot_plugin_localstore as localstore

from .config import OBLPConfig
from .backend import LuckPermsClient
from .backend.models import ContextSet, PermissionNode, QueryOptions, PermissionDecision
from .backend.runtime import get_backend, set_backend
from .core.registry import register_node
from .core.context_provider import register_context_provider, ContextProvider
from .adapter import set_resolver, require, require_any, require_all, get_context
from .adapter.context import LPContext

__version__ = "0.2.0"
plugin_config = get_plugin_config(OBLPConfig)
PLUGIN_MESSAGE_FILE = str(localstore.get_plugin_data_file("messages.yml"))

__plugin_meta__ = PluginMetadata(
    name="nonebot-plugin-onebot-luckperms",
    description="Official LuckPerms REST integration for NoneBot2 + OneBot",
    usage="Use require() for official permission checks; /lp for supported REST operations",
    type="library",
    homepage="https://github.com/XChen446/nonebot-plugin-onebot-luckperms",
    config=OBLPConfig,
    supported_adapters={"~onebot.v11"},
)

__all__ = [
    "register_node", "require", "require_any", "require_all", "get_context",
    "set_resolver", "ContextSet", "PermissionNode", "QueryOptions",
    "PermissionDecision", "get_backend", "LPContext",
    "register_context_provider", "ContextProvider",
]

_initialized = False


def _register_builtin_nodes():
    # Discovery only. Default grants belong to LuckPerms, never this registry.
    for key in (
        "luckperms.*", "luckperms.help", "luckperms.info", "luckperms.sync",
        "luckperms.check", "luckperms.tree", "luckperms.editor",
        "luckperms.applyedits", "luckperms.trusteditor", "luckperms.user.info", "luckperms.user.permission",
        "luckperms.user.parent", "luckperms.user.promote", "luckperms.user.demote",
        "luckperms.user.clear", "luckperms.user.create", "luckperms.user.delete",
        "luckperms.user.list", "luckperms.group.info", "luckperms.group.permission",
        "luckperms.group.parent", "luckperms.group.setweight",
        "luckperms.group.setdisplayname", "luckperms.group.clear",
        "luckperms.group.listmembers", "luckperms.group.create",
        "luckperms.group.delete", "luckperms.group.list", "luckperms.track",
    ):
        register_node(key, "Official backend command permission", default=False)
    for kind in ("user", "group"):
        register_node(f"luckperms.{kind}.check", default=False)
        for action in ("set", "unset", "settemp", "unsettemp", "info", "check"):
            register_node(f"luckperms.{kind}.permission.{action}", default=False)
        for action in ("add", "remove", "set", "clear", "info"):
            register_node(f"luckperms.{kind}.parent.{action}", default=False)
    for action in ("create", "delete", "list", "info", "set", "append", "remove", "clear"):
        register_node(f"luckperms.track.{action}", default=False)


_register_builtin_nodes()


async def _init():
    global _initialized
    if _initialized:
        return
    from .adapter.identity import get_resolver, OneBotV11Resolver
    from .commands import register_admin_commands
    from .message import load_messages
    editor_manager = None

    client = LuckPermsClient(
        plugin_config.oblp_rest_url,
        api_key=plugin_config.oblp_rest_api_key or None,
        timeout=plugin_config.oblp_request_timeout,
    )
    try:
        await client.start()
        health = await client.health()
        if not isinstance(health, dict) or health.get("healthy") is not True:
            raise RuntimeError("Official LuckPerms backend is unhealthy")
        from .bootstrap import rebuild_envsuperusers
        await rebuild_envsuperusers(client, get_driver().config.superusers)
        await load_messages(PLUGIN_MESSAGE_FILE)
        if get_resolver() is None:
            set_resolver(OneBotV11Resolver())
        if plugin_config.oblp_editor_bridge_url:
            from .editor.bridge import EditorBridgeClient
            from .editor.sessions import EditorSessionManager, set_editor_manager
            bridge = EditorBridgeClient(plugin_config.oblp_editor_bridge_url, plugin_config.oblp_editor_bridge_key, timeout=plugin_config.oblp_editor_timeout)
            editor_manager = EditorSessionManager(bridge)
            await bridge.start()
            editor_health = await bridge.health()
            if editor_health.get('healthy') is not True:
                raise RuntimeError('Official editor bridge is unhealthy')
            set_editor_manager(editor_manager)
        register_admin_commands()
        set_backend(client)
    except BaseException:
        set_backend(None)
        if editor_manager is not None:
            from .editor.sessions import set_editor_manager
            set_editor_manager(None)
            await editor_manager.close()
        await client.close()
        raise
    _initialized = True
    logger.info("OBLP initialized with official LuckPerms REST backend")


async def _shutdown():
    global _initialized
    client = get_backend()
    set_backend(None)
    _initialized = False
    from .editor.sessions import get_editor_manager, set_editor_manager
    manager = get_editor_manager()
    set_editor_manager(None)
    if manager is not None:
        await manager.close()
    if client is not None:
        await client.close()


driver = get_driver()
driver.on_startup(_init)
driver.on_shutdown(_shutdown)
