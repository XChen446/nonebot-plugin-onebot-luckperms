"""Offline wheel-only checks. Run via scripts/test-installed.py, not pytest.

The runner copies this file outside the checkout and uses Python isolated mode.
No startup hook is executed: loading a managed service must remain lazy.
"""
from importlib import metadata, resources
from pathlib import Path
import hashlib
import io
import json
import re
import zipfile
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
    socket.socket.connect = forbidden
    socket.socket.connect_ex = forbidden
    socket.create_connection = forbidden
    socket.getaddrinfo = forbidden
    # Keep Popen a class: Windows asyncio subclasses it during import.
    subprocess.Popen.__init__ = forbidden

    import nonebot
    nonebot.init(driver="~aiohttp", _env_file=None)
    assert nonebot.load_plugin("nonebot_plugin_localstore") is not None
    import nonebot_plugin_localstore as store
    store.BASE_DATA_DIR = Path.cwd() / "data"
    plugin = nonebot.load_plugin(PACKAGE)
    assert plugin is not None, "NoneBot failed to load installed plugin"
    module = plugin.module
    roots = {Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib")}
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
        "register_context_provider", "ContextProvider",
    }
    assert expected <= set(module.__all__)
    assert len(module.__all__) == len(set(module.__all__))
    for name in module.__all__:
        assert hasattr(module, name), f"missing public export: {name}"
    assert plugin.metadata.config is module.OBLPConfig
    from pydantic import ValidationError
    config = module.OBLPConfig()
    assert config.oblp_rest_url.startswith("http://127.0.0.1:")
    # Enable these exact assertions when the managed contract lands. Construct
    # and resolve only; never call the startup service even in managed mode.
    fields = getattr(module.OBLPConfig, "model_fields", None)
    if fields is None:
        fields = module.OBLPConfig.__fields__
    if "oblp_backend_mode" in fields:
        assert config.oblp_backend_mode == "external"
        managed = module.OBLPConfig(oblp_backend_mode="managed")
        from nonebot_plugin_onebot_luckperms.standalone.versions import resolve_version
        assert resolve_version(managed.oblp_standalone_version) is not None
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
    # The wheel carries only our extension, never official Standalone/REST or
    # bundled LP/test dependencies. Missing resources are a hard packaging error.
    resource_root = resources.files(PACKAGE).joinpath("standalone", "resources")
    manifest_file = resource_root.joinpath("bridges.json")
    assert manifest_file.is_file(), "missing packaged bridge manifest"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest["schema"] == 1
    assert set(manifest["profiles"]) == {"5.5.15", "5.5.93"}
    allowed_jars = set()
    for version, entry in manifest["profiles"].items():
        filename = f"editor-bridge-lp-{version}.jar"
        assert entry["file"] == filename
        assert re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
        jar = resource_root.joinpath(filename)
        assert jar.is_file(), f"missing packaged bridge: {filename}"
        content = jar.read_bytes()
        assert hashlib.sha256(content).hexdigest() == entry["sha256"]
        allowed_jars.add(f"{PACKAGE}/standalone/resources/{filename}")
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
            profile = archive.read("org/oblp/editorbridge/LpProfile.class")
            assert version.encode() in profile and ("lp-" + version).encode() in profile
            assert "org/oblp/editorbridge/EditorBridgeExtension.class" in names
            for name in names:
                if name.endswith(".class"):
                    assert name.startswith("org/oblp/editorbridge/"), f"bundled dependency: {name}"
                    assert not any(part in name for part in ("Tests", "Test$", "org/junit/")), name
    shipped_jars = {str(file).replace("\\", "/") for file in distribution.files if str(file).endswith(".jar")}
    assert shipped_jars == allowed_jars, "wheel contains unexpected/official JARs"
    print(f"installed wheel smoke OK: Python {sys.version.split()[0]}, {module.__file__}")


if __name__ == "__main__":
    main()
