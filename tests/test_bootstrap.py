"""Lifecycle tests: official health and no automatic grants/migrations."""
from unittest.mock import AsyncMock

import pytest
import nonebot_plugin_onebot_luckperms as plugin
from nonebot_plugin_onebot_luckperms.backend.runtime import get_backend, set_backend
from nonebot_plugin_onebot_luckperms.core.registry import NodeRegistry


@pytest.fixture
def bootstrap(monkeypatch):
    import asyncio
    from nonebot_plugin_onebot_luckperms.editor.sessions import set_editor_manager
    monkeypatch.setattr(plugin, "_initialized", False)
    monkeypatch.setattr(plugin, "_commands_registered", False)
    monkeypatch.setattr(plugin, "_lifecycle_lock", asyncio.Lock())
    monkeypatch.setattr(plugin, "_service", None)
    monkeypatch.setattr(plugin.plugin_config, "oblp_backend_mode", "external")
    monkeypatch.setattr(plugin.plugin_config, "oblp_editor_bridge_url", "")
    set_editor_manager(None)
    set_backend(None)
    import nonebot_plugin_onebot_luckperms.bootstrap as env_bootstrap
    monkeypatch.setattr(env_bootstrap, "rebuild_envsuperusers", AsyncMock())
    yield
    set_backend(None)


async def test_unhealthy_backend_never_publishes_client(bootstrap, monkeypatch):
    client = AsyncMock()
    client.health.return_value = {"healthy": False, "details": {}}
    monkeypatch.setattr(plugin, "LuckPermsClient", lambda *a, **k: client)
    with pytest.raises(RuntimeError):
        await plugin._init()
    client.close.assert_awaited_once()
    assert get_backend() is None
    assert not plugin._initialized


async def test_startup_and_shutdown_close_official_client(bootstrap, monkeypatch):
    from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient
    import nonebot_plugin_onebot_luckperms.commands as commands
    import nonebot_plugin_onebot_luckperms.message as messages
    client = LuckPermsClient("http://127.0.0.1:8080")
    monkeypatch.setattr(client, "start", AsyncMock())
    monkeypatch.setattr(client, "health", AsyncMock(return_value={"healthy": True, "details": {}}))
    monkeypatch.setattr(client, "close", AsyncMock())
    monkeypatch.setattr(plugin, "LuckPermsClient", lambda *a, **k: client)
    monkeypatch.setattr(commands, "register_admin_commands", lambda: None)
    monkeypatch.setattr(messages, "load_messages", AsyncMock())
    await plugin._init()
    assert get_backend() is client
    await plugin._init()
    client.start.assert_awaited_once()
    await plugin._shutdown()
    client.close.assert_awaited_once()
    assert get_backend() is None
    assert not plugin._initialized


async def test_failed_command_registration_closes_unpublished_client(bootstrap, monkeypatch):
    import nonebot_plugin_onebot_luckperms.commands as commands
    import nonebot_plugin_onebot_luckperms.message as messages
    client = AsyncMock()
    client.health.return_value = {"healthy": True, "details": {}}
    monkeypatch.setattr(plugin, "LuckPermsClient", lambda *a, **k: client)
    monkeypatch.setattr(messages, "load_messages", AsyncMock())
    def fail():
        assert get_backend() is None
        raise RuntimeError("registration failed")
    monkeypatch.setattr(commands, "register_admin_commands", fail)
    with pytest.raises(RuntimeError, match="registration failed"):
        await plugin._init()
    client.close.assert_awaited_once()
    assert get_backend() is None
    assert not plugin._initialized


def test_builtin_registration_has_no_default_grants():
    plugin._register_builtin_nodes()
    assert NodeRegistry.get("luckperms.*") is not None
    assert all(not item.get("default", False) for item in NodeRegistry.list_all())
    assert not hasattr(plugin, "get_store")
