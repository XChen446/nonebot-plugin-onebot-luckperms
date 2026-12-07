"""Offline wheel-only checks. Run via scripts/test-installed.py, not pytest.

The runner copies this file outside the checkout and uses Python isolated mode.
No startup hook is executed: loading a managed service must remain lazy.
"""
from importlib import metadata, resources
from pathlib import Path
import socket
import subprocess
import sys
import sysconfig

PACKAGE = "nonebot_plugin_onebot_luckperms"


def forbidden(*args, **kwargs):
    raise AssertionError("wheel smoke must not connect or launch a process")


def main():
    assert not list(Path.cwd().iterdir()), "smoke requires an empty working directory"
    assert sys.flags.isolated, "smoke requires Python -I"
    # Older Windows Python platform.system() probes `cmd /c ver`. aiohttp only
    # needs the OS name here: derive that real fact without launching a process.
    if sys.platform == "win32":
        import platform
        platform.system = lambda: "Windows"
    # Windows asyncio may build its private self-pipe with socketpair's TCP
    # fallback. Prepare infrastructure BEFORE application imports/guards; never
    # exempt application loopback connections from the guards below.
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        _guarded_smoke(loop)
    finally:
        loop.close()


def _guarded_smoke(loop):
    socket.socket.connect = forbidden
    socket.socket.connect_ex = forbidden
    socket.create_connection = forbidden
    socket.getaddrinfo = forbidden
    # Keep Popen a class: Windows asyncio subclasses it during import.
    subprocess.Popen.__init__ = forbidden

    # Import the library under the same no-network/no-process guards. Inspect
    # its public entry point, but never call it (property lookup launches Java).
    import java_utilities
    assert callable(java_utilities.lookup_property)

    import nonebot
    nonebot.init(driver="~aiohttp", _env_file=None)
    assert nonebot.load_plugin("nonebot_plugin_localstore") is not None
    import nonebot_plugin_localstore as store
    store.BASE_DATA_DIR = Path.cwd() / "data"
    plugin = nonebot.load_plugin(PACKAGE)
    assert plugin is not None, "NoneBot failed to load installed plugin"
    module = plugin.module
    roots = {Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib")}
    assert any(Path(java_utilities.__file__).resolve().is_relative_to(root) for root in roots)
    for name, loaded in tuple(sys.modules.items()):
        if name == PACKAGE or name.startswith(PACKAGE + "."):
            location = Path(loaded.__file__).resolve()
            assert any(location.is_relative_to(root) for root in roots), (name, location)
    assert module.get_backend() is None, "load must not start a backend"
    assert not module._initialized
    assert getattr(module, "_service", None) is None
    expected = {
        "register_node", "require", "require_any", "require_all", "get_context",
        "set_resolver", "ContextSet", "PermissionNode", "QueryOptions",
        "PermissionDecision", "get_backend", "LPContext",
        "register_context_provider", "ContextProvider", "get_startup_result",
        "check_permission_result", "get_check_result", "Fault", "CheckResult",
        "OperationResult", "format_fault", "report_fault",
    }
    assert expected <= set(module.__all__)
    assert len(module.__all__) == len(set(module.__all__))
    for name in module.__all__:
        assert hasattr(module, name), f"missing public export: {name}"
    from nonebot_plugin_onebot_luckperms import adapter, faults, message
    assert module.check_permission_result is adapter.check_permission_result
    assert module.get_check_result is adapter.get_check_result
    assert module.Fault is faults.Fault and module.CheckResult is faults.CheckResult
    assert module.OperationResult is faults.OperationResult
    assert module.format_fault is message.format_fault and module.report_fault is message.report_fault
    import asyncio
    async def diagnostic_readback():
        assert asyncio.current_task() is not None
        assert module.get_check_result() is None and module.get_context() is None
        with socket.socket() as probe:
            actions = (
                lambda: probe.connect(("127.0.0.1", 1)),
                lambda: probe.connect_ex(("127.0.0.1", 1)),
                lambda: socket.create_connection(("127.0.0.1", 1)),
                lambda: socket.getaddrinfo("localhost", 1),
                lambda: subprocess.Popen([sys.executable, "-c", "pass"]),
            )
            for action in actions:
                try:
                    action()
                except AssertionError as error:
                    assert error.args == ("wheel smoke must not connect or launch a process",)
                else:
                    raise AssertionError("application isolation guard did not block")
    loop.run_until_complete(diagnostic_readback())
    assert module.get_startup_result() is None
    fault = module.Fault("transport", "preread", "rest")
    result = module.OperationResult("not_started", False, fault=fault)
    assert module.format_fault(fault, result) == "backend_unavailable"
    assert plugin.metadata.config is module.OBLPConfig
    from pydantic import ValidationError
    config = module.OBLPConfig()
    assert not hasattr(config, "oblp_standalone_download_timeout")
    assert config.oblp_rest_url.startswith("http://127.0.0.1:")
    # Enable these exact assertions when the managed contract lands. Construct
    # and resolve only; never call the startup service even in managed mode.
    fields = getattr(module.OBLPConfig, "model_fields", None)
    if fields is None:
        fields = module.OBLPConfig.__fields__
    if "oblp_backend_mode" in fields:
        assert config.oblp_backend_mode == "managed"
        external = module.OBLPConfig(oblp_backend_mode="external")
        from nonebot_plugin_onebot_luckperms.standalone.versions import resolve_version
        assert resolve_version(external.oblp_standalone_version) is not None
        assert resolve_version(None) == resolve_version("")
        try:
            module.OBLPConfig(oblp_backend_mode="invalid")
        except ValidationError:
            pass
        else:
            raise AssertionError("invalid backend mode accepted")
    for field in ("oblp_request_timeout", "oblp_context_timeout", "oblp_editor_timeout"):
        for bad in (0, -1, 121):
            try:
                module.OBLPConfig(**{field: bad})
            except ValidationError:
                pass
            else:
                raise AssertionError(f"{field} accepted {bad}")
    secret = "wheel-smoke-not-a-real-credential"
    assert secret not in repr(module.OBLPConfig(oblp_rest_api_key=secret, oblp_editor_bridge_key=secret))
    assert resources.files(PACKAGE).joinpath("py.typed").is_file()
    distribution = metadata.distribution("nonebot-plugin-onebot-luckperms")
    assert any(str(file) == f"{PACKAGE}/py.typed" for file in distribution.files)
    assert distribution.version == module.__version__
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    java_requirements = [Requirement(value) for value in distribution.requires or ()
                         if canonicalize_name(Requirement(value).name) == "java-utilities"]
    assert len(java_requirements) == 1, "wheel must declare the Java utility dependency"
    java_requirement = java_requirements[0]
    assert java_requirement.marker is None and str(java_requirement.specifier) == "<1,>=0.3.0"
    java_distribution = metadata.distribution("java-utilities")
    assert java_distribution.version in java_requirement.specifier
    if java_distribution.version == "0.3.0":
        assert not java_distribution.requires, "locked Java utility has no third-party dependencies"
    # Plugin-owned executable Java assets come from the official release at
    # runtime, never this wheel. The dependency's own helper JAR is separate.
    shipped = {str(file).replace("\\", "/") for file in distribution.files}
    assert not any(name.endswith((".jar", ".class", ".log")) for name in shipped), "wheel must not carry Java binaries or logs"
    assert not any("report" in name.lower() or "/evidence/" in name or ".agent-teams" in name for name in shipped), "wheel must not carry diagnostic reports"
    assert f"{PACKAGE}/faults.py" in shipped
    assert not any("/standalone/resources/" in name for name in shipped), "wheel must not carry generated bridge resources"
    from nonebot_plugin_onebot_luckperms.standalone.loader import ensure_bridge_resource, release_tag
    assert callable(ensure_bridge_resource)
    assert release_tag() == "v" + distribution.version
    print(f"installed wheel smoke OK: Python {sys.version.split()[0]}, {module.__file__}")


if __name__ == "__main__":
    main()
