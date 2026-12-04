"""Real NoneBot driver fixture, fake transports: lifecycle, NOT backend auth E2E."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import nonebot
import pytest

import nonebot_plugin_onebot_luckperms as plugin
from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient
from nonebot_plugin_onebot_luckperms.backend.runtime import get_backend, set_backend
from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
from nonebot_plugin_onebot_luckperms.editor.sessions import (
    EditorSessionManager, get_editor_manager, set_editor_manager,
)


@pytest.fixture
async def lifecycle(monkeypatch):
    import nonebot_plugin_onebot_luckperms.bootstrap as bootstrap
    import nonebot_plugin_onebot_luckperms.commands as commands
    import nonebot_plugin_onebot_luckperms.message as messages
    import nonebot_plugin_onebot_luckperms.editor.bridge as bridges
    import nonebot_plugin_onebot_luckperms.editor.sessions as sessions
    import nonebot_plugin_onebot_luckperms.adapter.identity as identity

    client = LuckPermsClient("http://127.0.0.1:8080")
    bridge = EditorBridgeClient("http://127.0.0.1:8081", "test-key")
    manager = EditorSessionManager(bridge)
    for resource in (client, bridge):
        resource.start = AsyncMock()
        resource.health = AsyncMock(return_value={"healthy": True})
        resource.close = AsyncMock()
    manager.close = AsyncMock()
    service = SimpleNamespace(
        start=AsyncMock(), close=AsyncMock(),
        rest_url="http://127.0.0.1:18080", rest_api_key="managed-rest-test-key",
        bridge_url="http://127.0.0.1:18081", bridge_key="managed-bridge-test-key",
    )
    env = AsyncMock()
    load = AsyncMock()
    register = Mock()
    client_factory = Mock(return_value=client)
    bridge_factory = Mock(return_value=bridge)
    manager_factory = Mock(return_value=manager)
    service_factory = Mock(return_value=service)
    monkeypatch.setattr(plugin, "_initialized", False)
    monkeypatch.setattr(plugin, "_commands_registered", False)
    monkeypatch.setattr(plugin, "_lifecycle_lock", asyncio.Lock())
    monkeypatch.setattr(plugin, "_service", None)
    monkeypatch.setattr(plugin, "_CLEANUP_TIMEOUT", 0.1)
    monkeypatch.setattr(plugin, "_create_startup_service", service_factory)
    monkeypatch.setattr(plugin, "LuckPermsClient", client_factory)
    monkeypatch.setattr(plugin.plugin_config, "oblp_editor_bridge_url", "http://127.0.0.1:8081")
    monkeypatch.setattr(bridges, "EditorBridgeClient", bridge_factory)
    monkeypatch.setattr(sessions, "EditorSessionManager", manager_factory)
    # Constructor injection must not replace the singleton's real type check.
    def publish_manager(value):
        if value is not None and not isinstance(value, EditorSessionManager):
            raise TypeError("manager must be EditorSessionManager or None")
        sessions._manager = value
    monkeypatch.setattr(sessions, "set_editor_manager", publish_manager)
    monkeypatch.setattr(bootstrap, "rebuild_envsuperusers", env)
    monkeypatch.setattr(messages, "load_messages", load)
    monkeypatch.setattr(commands, "register_admin_commands", register)
    monkeypatch.setattr(identity, "get_resolver", lambda: None)
    monkeypatch.setattr(plugin, "set_resolver", Mock())
    set_backend(None)
    set_editor_manager(None)
    state = SimpleNamespace(
        client=client, bridge=bridge, manager=manager, service=service,
        env=env, load=load, register=register, client_factory=client_factory,
        bridge_factory=bridge_factory, manager_factory=manager_factory,
        service_factory=service_factory,
    )
    yield state
    # Never suppress leaked tasks/warnings: every test must settle owned closers.
    await plugin._shutdown()
    assert not plugin._cleanup_tasks
    set_backend(None)
    set_editor_manager(None)


@pytest.mark.parametrize("point,client_owned,bridge_owned,manager_owned", [
    ("service_factory", False, False, False),
    ("service.start", False, False, False),
    ("client_factory", False, False, False),
    ("client.start", True, False, False),
    ("client.health", True, False, False),
    ("env", True, False, False),
    ("load", True, False, False),
    ("resolver", True, False, False),
    ("bridge_factory", True, False, False),
    ("manager_factory", True, True, False),
    ("bridge.start", True, True, True),
    ("bridge.health", True, True, True),
    ("register", True, True, True),
    ("publish_backend", True, True, True),
    ("publish_manager", True, True, True),
])
@pytest.mark.parametrize("cancel", [False, True])
async def test_each_startup_failure_keeps_primary_and_releases_owned_resources(
    lifecycle, monkeypatch, point, client_owned, bridge_owned, manager_owned, cancel,
):
    state = lifecycle
    primary = asyncio.CancelledError("startup cancelled") if cancel else RuntimeError("startup failed")
    if point == "resolver":
        target = plugin.set_resolver
    elif point in {"publish_backend", "publish_manager"}:
        setter = set_backend if point == "publish_backend" else set_editor_manager
        def fail_publish(value):
            if value is not None:
                raise primary
            setter(None)
        if point == "publish_backend":
            monkeypatch.setattr(plugin, "set_backend", fail_publish)
        if point == "publish_manager":
            import nonebot_plugin_onebot_luckperms.editor.sessions as sessions
            monkeypatch.setattr(sessions, "set_editor_manager", fail_publish)
        target = None
    else:
        target = state
        for part in point.split("."):
            target = getattr(target, part)
    if target is not None:
        target.side_effect = primary
    with pytest.raises(type(primary)) as caught:
        await plugin._init()
    assert caught.value is primary
    assert state.client.close.await_count == int(client_owned)
    assert state.bridge.close.await_count == int(bridge_owned)
    assert state.manager.close.await_count == int(manager_owned)
    assert state.service.close.await_count == int(point != "service_factory")
    assert get_backend() is None
    assert get_editor_manager() is None
    assert plugin._service is None
    assert not plugin._initialized


@pytest.mark.parametrize("bad_health", [None, {}, {"healthy": False}, {"healthy": 1}])
@pytest.mark.parametrize("transport", ["client", "bridge"])
async def test_health_requires_literal_true(lifecycle, bad_health, transport):
    getattr(lifecycle, transport).health.return_value = bad_health
    with pytest.raises(RuntimeError, match="unhealthy"):
        await plugin._init()
    lifecycle.client.close.assert_awaited_once()
    assert get_backend() is None
    assert get_editor_manager() is None


@pytest.mark.parametrize("close_error", [RuntimeError("manager close failed"), asyncio.CancelledError("manager cancelled")])
async def test_failed_init_manager_close_cannot_mask_primary_or_skip_rest(lifecycle, close_error):
    primary = ValueError("command failure")
    lifecycle.register.side_effect = primary
    lifecycle.manager.close.side_effect = close_error
    lifecycle.client.close.side_effect = OSError("REST close failed")
    with pytest.raises(ValueError) as caught:
        await plugin._init()
    assert caught.value is primary
    lifecycle.manager.close.assert_awaited_once()
    lifecycle.bridge.close.assert_awaited_once()
    lifecycle.client.close.assert_awaited_once()
    lifecycle.service.close.assert_awaited_once()
    assert get_backend() is None


@pytest.mark.parametrize("close_error", [RuntimeError("manager close failed"), asyncio.CancelledError("manager cancelled")])
async def test_shutdown_manager_failure_still_closes_other_resources(lifecycle, close_error):
    await plugin._init()
    lifecycle.manager.close.side_effect = close_error
    with pytest.raises(type(close_error)) as caught:
        await plugin._shutdown()
    assert caught.value is close_error
    lifecycle.client.close.assert_awaited_once()
    lifecycle.bridge.close.assert_awaited_once()
    lifecycle.service.close.assert_awaited_once()
    assert get_backend() is None
    assert get_editor_manager() is None
    assert not plugin._initialized
    await plugin._shutdown()
    lifecycle.manager.close.assert_awaited_once()


async def test_concurrent_init_single_owner_and_repeated_shutdown(lifecycle):
    entered, release = asyncio.Event(), asyncio.Event()
    async def start():
        entered.set()
        await release.wait()
    lifecycle.client.start.side_effect = start
    first = asyncio.create_task(plugin._init())
    await entered.wait()
    second = asyncio.create_task(plugin._init())
    await asyncio.sleep(0)
    assert get_backend() is None
    assert not second.done()
    release.set()
    await asyncio.gather(first, second)
    assert get_backend() is lifecycle.client
    lifecycle.client_factory.assert_called_once()
    lifecycle.register.assert_called_once()
    await asyncio.gather(plugin._shutdown(), plugin._shutdown())
    lifecycle.client.close.assert_awaited_once()
    await plugin._init()
    lifecycle.register.assert_called_once()  # registrations survive shutdown
    await plugin._shutdown()
    assert lifecycle.client.close.await_count == 2


async def test_shutdown_waits_for_inflight_init_then_unpublishes(lifecycle):
    entered, release = asyncio.Event(), asyncio.Event()
    async def health():
        entered.set()
        await release.wait()
        return {"healthy": True}
    lifecycle.client.health.side_effect = health
    init = asyncio.create_task(plugin._init())
    await entered.wait()
    shutdown = asyncio.create_task(plugin._shutdown())
    await asyncio.sleep(0)
    assert not shutdown.done()
    release.set()
    await asyncio.gather(init, shutdown)
    assert not plugin._initialized
    assert get_backend() is None
    lifecycle.client.close.assert_awaited_once()


async def test_init_waits_for_shutdown_before_allocating_new_resources(lifecycle):
    await plugin._init()
    entered, release = asyncio.Event(), asyncio.Event()
    async def close():
        entered.set()
        await release.wait()
    lifecycle.client.close.side_effect = close
    shutdown = asyncio.create_task(plugin._shutdown())
    await entered.wait()
    init = asyncio.create_task(plugin._init())
    await asyncio.sleep(0)
    assert lifecycle.client_factory.call_count == 1
    assert not init.done()
    release.set()
    await asyncio.gather(shutdown, init)
    assert lifecycle.client_factory.call_count == 2
    assert get_backend() is lifecycle.client
    lifecycle.client.close.side_effect = None


async def test_cancelled_lock_waiter_does_not_touch_owner(lifecycle):
    entered, release = asyncio.Event(), asyncio.Event()
    async def start():
        entered.set()
        await release.wait()
    lifecycle.client.start.side_effect = start
    owner = asyncio.create_task(plugin._init())
    await entered.wait()
    waiter = asyncio.create_task(plugin._shutdown())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    lifecycle.client.close.assert_not_awaited()
    release.set()
    await owner
    assert get_backend() is lifecycle.client


@pytest.mark.parametrize("during_init", [False, True])
async def test_real_task_cancel_during_startup_or_shutdown_still_attempts_every_close(lifecycle, during_init):
    entered, release = asyncio.Event(), asyncio.Event()
    async def block():
        entered.set()
        await release.wait()
    if during_init:
        lifecycle.bridge.start.side_effect = block
        task = asyncio.create_task(plugin._init())
    else:
        await plugin._init()
        lifecycle.manager.close.side_effect = block
        task = asyncio.create_task(plugin._shutdown())
    await entered.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    lifecycle.manager.close.assert_awaited_once()
    lifecycle.bridge.close.assert_awaited_once()
    lifecycle.client.close.assert_awaited_once()
    lifecycle.service.close.assert_awaited_once()
    assert get_backend() is None
    assert not plugin._initialized


@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancel_during_failed_init_cleanup_chains_primary(lifecycle, cancel_count):
    primary = ValueError("registration failed")
    lifecycle.register.side_effect = primary
    entered, release = asyncio.Event(), asyncio.Event()
    async def close():
        entered.set()
        await release.wait()
    lifecycle.manager.close.side_effect = close
    raised_cancellation = []
    async def initialize():
        with pytest.raises(asyncio.CancelledError) as caught:
            await plugin._init()
        # Assert the exact exception produced by our coroutine, BEFORE Task's
        # version-dependent cancellation transport adds any context wrappers.
        assert caught.value.__cause__ is primary
        raised_cancellation.append(caught.value)
        raise caught.value
    task = asyncio.create_task(initialize())
    await entered.wait()
    for _ in range(cancel_count):
        task.cancel()  # repeated cancellation must not reset the cleanup deadline
    release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert task.cancelled()
    assert len(raised_cancellation) == 1
    # Python 3.10 Future._make_cancelled_error creates a fresh CancelledError
    # whose __context__ is the original; 3.11+ normally propagate the original.
    # Preserve the primary across either transport, not an assumed Task ABI.
    chain, pending = [], [caught.value]
    while pending:
        error = pending.pop()
        if any(error is item for item in chain):
            continue
        chain.append(error)
        pending.extend(link for link in (error.__cause__, error.__context__) if link is not None)
    assert any(error is raised_cancellation[0] for error in chain)
    assert any(error is primary for error in chain)
    lifecycle.client.close.assert_awaited_once()
    assert get_backend() is None


async def test_cleanup_deadline_does_not_deadlock_on_cancel_resistant_closer(lifecycle, monkeypatch):
    await plugin._init()
    monkeypatch.setattr(plugin, "_CLEANUP_TIMEOUT", 0.02)
    entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def resistant_close():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
    lifecycle.manager.close.side_effect = resistant_close
    try:
        with pytest.raises(TimeoutError, match="deadline"):
            await asyncio.wait_for(plugin._shutdown(), timeout=0.5)
        await cancelled.wait()
        assert plugin._cleanup_tasks  # retained, not abandoned/unobserved
        with pytest.raises(RuntimeError, match="cleanup is still running"):
            await plugin._init()
        assert lifecycle.client_factory.call_count == 1
        lifecycle.client.close.assert_awaited_once()
        lifecycle.bridge.close.assert_awaited_once()
        assert get_backend() is None
        assert get_editor_manager() is None
    finally:
        release.set()
        await asyncio.gather(*tuple(plugin._cleanup_tasks))
        await asyncio.sleep(0)
    assert not plugin._cleanup_tasks


async def test_failed_cleanup_never_publishes_and_next_init_waits(lifecycle):
    primary = RuntimeError("init failed")
    lifecycle.register.side_effect = primary
    entered, release = asyncio.Event(), asyncio.Event()
    async def close():
        entered.set()
        await release.wait()
    lifecycle.client.close.side_effect = close
    failing = asyncio.create_task(plugin._init())
    await entered.wait()
    lifecycle.register.side_effect = None
    retry = asyncio.create_task(plugin._init())
    await asyncio.sleep(0)
    assert get_backend() is None
    assert not plugin._initialized
    assert lifecycle.client_factory.call_count == 1
    release.set()
    with pytest.raises(RuntimeError) as caught:
        await failing
    assert caught.value is primary
    await retry
    assert get_backend() is lifecycle.client
    lifecycle.client.close.side_effect = None


async def test_external_mode_without_editor_owns_only_rest_client(lifecycle, monkeypatch):
    monkeypatch.setattr(plugin.plugin_config, "oblp_editor_bridge_url", "")
    lifecycle.service_factory.return_value = None
    await plugin._init()
    assert get_editor_manager() is None
    assert plugin._service is None
    lifecycle.bridge_factory.assert_not_called()
    lifecycle.service.start.assert_not_awaited()
    await plugin._shutdown()
    lifecycle.client.close.assert_awaited_once()
    lifecycle.bridge.close.assert_not_awaited()
    lifecycle.service.close.assert_not_awaited()


async def test_repeated_shutdown_cancel_keeps_original_deadline(lifecycle, monkeypatch):
    await plugin._init()
    monkeypatch.setattr(plugin, "_CLEANUP_TIMEOUT", 0.02)
    entered, release = asyncio.Event(), asyncio.Event()
    async def close():
        entered.set()
        await release.wait()
    lifecycle.manager.close.side_effect = close
    task = asyncio.create_task(plugin._shutdown())
    await entered.wait()
    deadline = asyncio.get_running_loop().time() + 0.5
    while not task.done() and asyncio.get_running_loop().time() < deadline:
        task.cancel()
        await asyncio.sleep(0.002)
    assert task.done(), "repeated cancellation must not extend the cleanup deadline"
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.gather(*tuple(plugin._cleanup_tasks))
    await asyncio.sleep(0)
    lifecycle.client.close.assert_awaited_once()
    assert get_backend() is None


async def test_managed_binding_overrides_external_urls_and_keys(lifecycle, monkeypatch):
    monkeypatch.setattr(plugin.plugin_config, "oblp_rest_url", "http://external.invalid")
    monkeypatch.setattr(plugin.plugin_config, "oblp_rest_api_key", "external-key")
    monkeypatch.setattr(plugin.plugin_config, "oblp_editor_bridge_url", "http://external-bridge.invalid")
    monkeypatch.setattr(plugin.plugin_config, "oblp_editor_bridge_key", "external-bridge-key")
    await plugin._init()
    lifecycle.client_factory.assert_called_once_with(
        lifecycle.service.rest_url, api_key=lifecycle.service.rest_api_key,
        timeout=plugin.plugin_config.oblp_request_timeout,
    )
    lifecycle.bridge_factory.assert_called_once_with(
        lifecycle.service.bridge_url, lifecycle.service.bridge_key,
        timeout=plugin.plugin_config.oblp_editor_timeout,
    )
    assert plugin._service is lifecycle.service


@pytest.mark.parametrize("field", ["rest_url", "rest_api_key", "bridge_url", "bridge_key"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_service_binding_failure_releases_started_owner_before_client_construction(
    lifecycle, field, cancel,
):
    primary = asyncio.CancelledError("binding cancelled") if cancel else RuntimeError("binding not ready")
    service = lifecycle.service
    class FailedBinding:
        start = service.start
        close = service.close
        def __getattr__(self, name):
            if name == field:
                raise primary
            return getattr(service, name)
    lifecycle.service_factory.return_value = FailedBinding()
    service.close.side_effect = OSError("close also failed")
    with pytest.raises(type(primary)) as caught:
        await plugin._init()
    assert caught.value is primary
    service.start.assert_awaited_once()
    service.close.assert_awaited_once()
    lifecycle.client_factory.assert_not_called()
    lifecycle.bridge_factory.assert_not_called()
    assert get_backend() is None
    assert get_editor_manager() is None
    assert plugin._service is None
    assert not plugin._initialized


def test_actual_external_factory_performs_no_localstore_or_service_construction(monkeypatch):
    import nonebot_plugin_onebot_luckperms.standalone.runtime as runtime
    from nonebot_plugin_onebot_luckperms.config import OBLPConfig
    assert OBLPConfig().oblp_backend_mode == "external"
    monkeypatch.setattr(plugin.plugin_config, "oblp_backend_mode", "external")
    def unexpected(*args, **kwargs):
        pytest.fail("external factory must not consult paths or construct managed service")
    monkeypatch.setattr(runtime, "ManagedStandalone", unexpected)
    monkeypatch.setattr(plugin.localstore, "get_plugin_cache_dir", unexpected)
    monkeypatch.setattr(plugin.localstore, "get_plugin_data_dir", unexpected)
    assert plugin._create_startup_service() is None


@pytest.mark.parametrize("explicit_cache", [False, True])
@pytest.mark.parametrize("explicit_data", [False, True])
def test_actual_managed_factory_passes_config_and_independent_localstore_defaults(
    monkeypatch, tmp_path, explicit_cache, explicit_data,
):
    import nonebot_plugin_onebot_luckperms.standalone.runtime as runtime
    monkeypatch.setattr(plugin.plugin_config, "oblp_backend_mode", "managed")
    cache = tmp_path / "cache"
    data = tmp_path / "data"
    configured_cache = str(tmp_path / "configured-cache") if explicit_cache else ""
    configured_data = str(tmp_path / "configured-data") if explicit_data else ""
    monkeypatch.setattr(plugin.plugin_config, "oblp_standalone_cache_dir", configured_cache)
    monkeypatch.setattr(plugin.plugin_config, "oblp_standalone_data_dir", configured_data)
    cache_default, data_default = Mock(return_value=cache), Mock(return_value=data)
    monkeypatch.setattr(plugin.localstore, "get_plugin_cache_dir", cache_default)
    monkeypatch.setattr(plugin.localstore, "get_plugin_data_dir", data_default)
    owner = object()
    constructor = Mock(return_value=owner)
    monkeypatch.setattr(runtime, "ManagedStandalone", constructor)
    assert plugin._create_startup_service() is owner
    constructor.assert_called_once_with(
        plugin.plugin_config,
        cache_dir=configured_cache or str(cache),
        data_dir=configured_data or str(data / "standalone"),
    )
    assert cache_default.call_count == int(not explicit_cache)
    assert data_default.call_count == int(not explicit_data)
    assert not cache.exists() and not data.exists()  # no actual process/file setup


def test_fixture_uses_real_nonebot_driver_and_plugin_load():
    assert plugin.driver is nonebot.get_driver()
    assert nonebot.get_plugin("nonebot_plugin_onebot_luckperms") is not None
