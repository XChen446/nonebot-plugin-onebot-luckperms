"""NoneBot/OneBot integration for the official LuckPerms REST backend."""
import asyncio

from nonebot import get_driver, get_plugin_config, require as require_plugin
from nonebot.log import logger
from nonebot.plugin import PluginMetadata

require_plugin("nonebot_plugin_localstore")
import nonebot_plugin_localstore as localstore

from .faults import Fault, CheckResult, OperationResult
from .message import format_fault, report_fault
from .standalone.retry import fault_for, report_failure
from .config import OBLPConfig
from .backend import LuckPermsClient
from .backend.models import (ActionQuery, ContextSet, PermissionNode, PermissionDecision,
                             QueryOptions, SearchQuery)
from .backend.runtime import get_backend, set_backend
from .core.registry import register_node
from .core.context_provider import register_context_provider, ContextProvider
from .core.holders import HolderReport
from .queries import (EnumerationLimitError, check_subject, effective_subjects,
                      find_holders, lookup_user, read_actions, read_effective_meta,
                      read_subject_identity, search_groups, search_users)
from .adapter import (set_resolver, require, require_any, require_all, get_context,
                      check_permission_result, get_check_result, identity_nodes,
                      read_identity, subject_for_user)
from .adapter.context import LPContext

__version__ = "0.2.10"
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
    "register_node", "require", "require_any", "require_all", "get_context", "check_permission_result", "get_check_result",
    "set_resolver", "ContextSet", "PermissionNode", "QueryOptions",
    "PermissionDecision", "get_backend", "LPContext",
    "subject_for_user", "identity_nodes", "read_identity", "SearchQuery",
    "find_holders", "search_users", "search_groups", "lookup_user",
    "read_subject_identity", "HolderReport", "ActionQuery",
    "read_effective_meta", "read_actions",
    "effective_subjects", "check_subject", "EnumerationLimitError",
    "register_context_provider", "ContextProvider", "get_startup_result",
    "Fault", "CheckResult", "OperationResult", "format_fault", "report_fault",
]

_initialized = False
_commands_registered = False
_lifecycle_lock = asyncio.Lock()
_CLEANUP_TIMEOUT = 5.0
# Keep late cancellation-resistant closers observable, without blocking shutdown.
_cleanup_tasks: set[asyncio.Task] = set()
_service = None
_startup_result = None


def get_startup_result():
    """Last safe initialization snapshot; never an authorization/readiness grant."""
    return _startup_result


def _register_builtin_nodes():
    # Discovery only. Default grants belong to LuckPerms, never this registry.
    for key in (
        "luckperms.*", "luckperms.help", "luckperms.info", "luckperms.sync",
        "luckperms.check", "luckperms.tree", "luckperms.log", "luckperms.editor",
        "luckperms.applyedits", "luckperms.applyedits.force", "luckperms.trusteditor",
        "luckperms.user.info", "luckperms.user.permission", "luckperms.user.meta",
        "luckperms.group.meta",
        "luckperms.user.parent", "luckperms.user.promote", "luckperms.user.demote",
        "luckperms.user.clear", "luckperms.user.create", "luckperms.user.delete",
        "luckperms.user.identity",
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
    # Ours, not an official command name: /lp find scans stored nodes for holders.
    register_node("luckperms.find", "Scan stored nodes for the holders of one key", default=False)


_register_builtin_nodes()


def _create_startup_service():
    """Integration seam: return an owned service with async start/close, or None.

    Construction must not acquire resources before returning. The lifecycle owns
    the object before awaiting start, including partial-start failure/cancellation.
    Official Standalone provisioning is integrated here by its owning module.
    """
    if plugin_config.oblp_backend_mode == "external":
        return None
    from .standalone.runtime import ManagedStandalone
    # Paths are owned by localstore; relocate them through its own settings.
    cache_dir, data_dir = standalone_paths()
    return ManagedStandalone(
        plugin_config,
        cache_dir=cache_dir,
        data_dir=data_dir,
    )


def standalone_paths():
    """Managed storage locations, resolved from inside the plugin.

    localstore infers the owning plugin from the call stack and raises outside a
    plugin context, so callers that hold a plugin reference must ask through here
    rather than importing localstore and calling it directly.
    """
    return (str(localstore.get_plugin_cache_dir()),
            str(localstore.get_plugin_data_dir() / "standalone"))


async def _close_resources(*resources):
    """Attempt all distinct closers concurrently within one total deadline.

    Caller cancellation does not cancel sibling closers. No unbounded shield or
    wait_for cancellation handshake: after the deadline cancel pending tasks and
    retain/observe them, since Python cannot force a cancellation-resistant task
    to terminate. Return errors so init can preserve its original failure.
    """
    errors = []
    cancellation = None
    returned = False

    async def close(resource, label):
        try:
            await resource.close()
        except BaseException as exc:
            report_failure(exc, "cleanup", "lifecycle", label)
            if not returned:
                errors.append(exc)

    def settled(task):
        _cleanup_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    tasks = set()
    seen = set()
    labels = ("editor", "bridge", "rest", "service")
    for index, resource in enumerate(resources):
        if resource is not None and id(resource) not in seen:
            seen.add(id(resource))
            task = asyncio.create_task(close(resource, labels[index] if index < len(labels) else "observer"))
            tasks.add(task)
            _cleanup_tasks.add(task)
            task.add_done_callback(settled)
    deadline = asyncio.get_running_loop().time() + _CLEANUP_TIMEOUT
    pending = tasks
    while pending:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        try:
            _, pending = await asyncio.wait(pending, timeout=remaining)
        except asyncio.CancelledError as exc:
            cancellation = exc
            # Continue only until the ORIGINAL deadline, even on repeated cancel.
    if pending:
        for task in pending:
            task.cancel()
        error = TimeoutError("OBLP resource cleanup deadline exceeded")
        report_failure(error, "cleanup", "lifecycle", "observer")
        errors.append(error)
    returned = True
    return errors, cancellation


async def _init():
    """Serialize init/init and init/shutdown; publish only a complete startup."""
    global _initialized, _commands_registered, _service, _startup_result
    async with _lifecycle_lock:
        if _initialized:
            return
        if any(not task.done() for task in _cleanup_tasks):
            raise RuntimeError("Previous OBLP resource cleanup is still running")
        from .adapter.identity import get_resolver, OneBotV11Resolver
        from .commands import register_admin_commands
        from .message import load_messages
        from .editor.sessions import set_editor_manager
        client = bridge = editor_manager = service = None
        phase, steps, write_attempted = "initialize", [], False
        _startup_result = None
        try:
            service = _create_startup_service()
            if service is not None:
                await service.start()
            if service is not None:
                steps.append("initialize")
            rest_url = service.rest_url if service is not None else plugin_config.oblp_rest_url
            rest_key = service.rest_api_key if service is not None else plugin_config.oblp_rest_api_key
            bridge_url = service.bridge_url if service is not None else plugin_config.oblp_editor_bridge_url
            bridge_key = service.bridge_key if service is not None else plugin_config.oblp_editor_bridge_key
            client = LuckPermsClient(
                rest_url,
                api_key=rest_key or None,
                timeout=plugin_config.oblp_request_timeout,
            )
            await client.start()
            phase = "health"
            health = await client.health()
            if not isinstance(health, dict) or health.get("healthy") is not True:
                raise RuntimeError("Official LuckPerms backend is unhealthy")
            steps.append("health")
            phase = "initialize"
            from .bootstrap import sync_envsuperusers
            write_attempted = True  # Reserved-group sync is nontransactional.
            await sync_envsuperusers(client, get_driver().config.superusers)
            steps.append("initialize")
            from .core.defaults import sync_default_nodes
            default_keys = await sync_default_nodes(client)
            if default_keys:
                # "add" is the established completed-step token for backend writes.
                steps.append("add")
            phase = "message_load"
            await load_messages(PLUGIN_MESSAGE_FILE)
            steps.append("message_load")
            phase = "initialize"
            if get_resolver() is None:
                set_resolver(OneBotV11Resolver())
            if bridge_url and getattr(service, "bridge_installed", True):
                from .editor.bridge import EditorBridgeClient
                from .editor.sessions import EditorSessionManager
                bridge = EditorBridgeClient(bridge_url, bridge_key, timeout=plugin_config.oblp_editor_timeout)
                editor_manager = EditorSessionManager(bridge)
                await bridge.start()
                phase = "health"
                editor_health = await bridge.health()
                if not isinstance(editor_health, dict) or editor_health.get("healthy") is not True:
                    raise RuntimeError("Official editor bridge is unhealthy")
                steps.append("health")
            phase = "initialize"
            if not _commands_registered:
                register_admin_commands()
                _commands_registered = True
            # No await between publication and committing the initialized state.
            set_editor_manager(editor_manager)
            set_backend(client)
            _service = service
            _initialized = True
            _startup_result = OperationResult("completed", True, tuple(steps))
        except BaseException as primary:
            fault = report_failure(primary, phase, "lifecycle", "startup")
            if not isinstance(primary, asyncio.CancelledError):
                for step in steps:
                    try:
                        logger.warning("OBLP startup confirmed_step={}", step)
                    except Exception:
                        pass
            # Do not fabricate a cancellation fault or expose its text.
            nested = getattr(primary, "operation_result", None)
            if isinstance(nested, OperationResult):
                write_attempted = nested.write_attempted
                steps.extend(nested.completed_steps)
            _startup_result = None if isinstance(primary, asyncio.CancelledError) else OperationResult("unknown" if write_attempted else "not_started", write_attempted, tuple(steps), fault)
            set_backend(None)
            set_editor_manager(None)
            _initialized = False
            # Bridge close is idempotent and independent: manager.close can fail
            # before reaching bridge.close (or resist cancellation entirely).
            errors, cancellation = await _close_resources(editor_manager, bridge, client, service)
            if _startup_result is not None:
                _startup_result = OperationResult(_startup_result.outcome, _startup_result.write_attempted, _startup_result.completed_steps, _startup_result.fault, tuple(fault_for(e, "cleanup", "lifecycle") for e in errors if not isinstance(e, asyncio.CancelledError)))
            if cancellation is not None and not isinstance(primary, asyncio.CancelledError):
                raise cancellation from primary
            raise
        logger.info("OBLP initialized with official LuckPerms REST backend")


async def _shutdown():
    global _initialized, _service
    async with _lifecycle_lock:
        from .editor.sessions import get_editor_manager, set_editor_manager
        client, manager, service = get_backend(), get_editor_manager(), _service
        set_backend(None)
        set_editor_manager(None)
        _service = None
        _initialized = False
        errors, cancellation = await _close_resources(
            manager, getattr(manager, "bridge", None), client, service,
        )
        if cancellation is not None:
            raise cancellation from (errors[0] if errors else None)
        if errors:
            # Cancellation from a closer is also control flow on shutdown.
            cancelled_close = next((e for e in errors if isinstance(e, asyncio.CancelledError)), None)
            raise cancelled_close if cancelled_close is not None else errors[0]


driver = get_driver()
driver.on_startup(_init)
driver.on_shutdown(_shutdown)
