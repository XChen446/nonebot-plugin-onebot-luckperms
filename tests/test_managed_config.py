"""Pure config matrix on native Pydantic and its v1 compatibility API.

The source is loaded without importing the plugin, so model construction cannot
trigger NoneBot loading, provisioning, network access or Java execution.
"""
import importlib.util
from pathlib import Path
import socket
import subprocess
import sys

import pydantic
import pytest


CONFIG_PATH = Path(__file__).resolve().parents[1] / "nonebot_plugin_onebot_luckperms" / "config.py"
TIMEOUTS = (
    ("oblp_standalone_startup_timeout", 60.0, 300),
    ("oblp_standalone_shutdown_timeout", 10.0, 60),
)
STRING_FIELDS = (
    "oblp_standalone_version", "oblp_standalone_cache_dir",
    "oblp_standalone_data_dir", "oblp_java_command",
)


@pytest.fixture(scope="module", params=["native", "v1"])
def config_api(request):
    """Execute the same config source against each available Pydantic API."""
    api = pydantic
    if request.param == "v1":
        import pydantic.v1 as api
    spec = importlib.util.spec_from_file_location("_oblp_pure_config_" + request.param, CONFIG_PATH)
    module = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as context:
        context.setitem(sys.modules, "pydantic", api)
        spec.loader.exec_module(module)
    return module.OBLPConfig, api.ValidationError


@pytest.fixture
def no_side_effects(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Config validation must not use network or start a process")
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


def test_external_defaults_preserve_existing_connection(config_api, no_side_effects):
    model, _ = config_api
    config = model()
    assert config.oblp_backend_mode == "external"
    assert config.oblp_rest_url == "http://127.0.0.1:8080"
    assert config.oblp_rest_api_key == ""
    assert config.oblp_request_timeout == 10.0
    assert config.oblp_context_timeout == 5.0
    assert config.oblp_editor_timeout == 30.0
    assert config.oblp_standalone_version == "5.5.93"
    assert config.oblp_standalone_cache_dir == config.oblp_standalone_data_dir == ""
    assert config.oblp_java_command == "java"
    assert not hasattr(config, "oblp_standalone_download_timeout")
    for field, default, _ in TIMEOUTS:
        assert getattr(config, field) == default
        assert type(getattr(config, field)) is float


def test_explicit_managed_fields_are_preserved(config_api, no_side_effects):
    model, _ = config_api
    config = model(
        oblp_backend_mode="managed", oblp_standalone_version="5.5.15",
        oblp_standalone_cache_dir="cache dir", oblp_standalone_data_dir="data dir",
        oblp_java_command="custom-java",
    )
    assert config.oblp_backend_mode == "managed"
    assert config.oblp_standalone_version == "5.5.15"
    assert config.oblp_standalone_cache_dir == "cache dir"
    assert config.oblp_standalone_data_dir == "data dir"
    assert config.oblp_java_command == "custom-java"


@pytest.mark.parametrize("value", ["MANAGED", "auto", "", None, True, 1, [], {}])
def test_backend_mode_rejects_invalid_literal(config_api, value):
    model, error = config_api
    with pytest.raises(error):
        model(oblp_backend_mode=value)


@pytest.mark.parametrize("field,default,maximum", TIMEOUTS)
@pytest.mark.parametrize("value", [1, 1.25, "1", "1.25", " 2.5 ", "1e1"])
def test_timeout_accepts_finite_numeric_environment_values(config_api, field, default, maximum, value):
    model, _ = config_api
    result = getattr(model(**{field: value}), field)
    assert result == float(value)
    assert type(result) is float


@pytest.mark.parametrize("field,default,maximum", TIMEOUTS)
def test_timeout_upper_bound_is_inclusive(config_api, field, default, maximum):
    model, error = config_api
    assert getattr(model(**{field: str(maximum)}), field) == float(maximum)
    with pytest.raises(error):
        model(**{field: maximum + 0.01})


@pytest.mark.parametrize("field,default,maximum", TIMEOUTS)
@pytest.mark.parametrize("value", [
    True, False, None, 0, -1, "0", "-1", "", "not-a-number", "true",
    float("nan"), float("inf"), float("-inf"),
    "NaN", "nan", "Inf", "+Infinity", "-Infinity", "1e9999", [], {},
])
def test_timeout_rejects_boolean_nonfinite_invalid_and_nonpositive_values(
    config_api, field, default, maximum, value,
):
    model, error = config_api
    with pytest.raises(error):
        model(**{field: value})


@pytest.mark.parametrize("field", STRING_FIELDS)
@pytest.mark.parametrize("value", [True, False, 1, 5.5, [], {}])
def test_new_string_fields_do_not_coerce_other_types(config_api, field, value):
    model, error = config_api
    with pytest.raises(error):
        model(**{field: value})


@pytest.mark.parametrize("field", STRING_FIELDS[1:])
def test_directory_and_command_fields_reject_none(config_api, field):
    model, error = config_api
    with pytest.raises(error):
        model(**{field: None})


@pytest.mark.parametrize("mode", ["external", "managed"])
@pytest.mark.parametrize("value", [None, "", "latest-compatible", "5.5.15", "5.5.93"])
def test_version_selectors_are_deferred_without_io(config_api, no_side_effects, mode, value):
    model, _ = config_api
    assert model(oblp_backend_mode=mode, oblp_standalone_version=value).oblp_standalone_version == value


@pytest.mark.parametrize("mode", ["external", "managed"])
def test_unsupported_version_is_opaque_until_managed_runtime(config_api, no_side_effects, mode):
    model, _ = config_api
    config = model(oblp_backend_mode=mode, oblp_standalone_version="unknown-external-release")
    assert config.oblp_standalone_version == "unknown-external-release"
    if mode == "managed":
        # Load the real pure resolver directly, not the package/NoneBot plugin.
        path = CONFIG_PATH.parent / "standalone" / "versions.py"
        spec = importlib.util.spec_from_file_location("_oblp_pure_versions", path)
        module = importlib.util.module_from_spec(spec)
        with pytest.MonkeyPatch.context() as context:
            context.setitem(sys.modules, spec.name, module)
            spec.loader.exec_module(module)
            with pytest.raises(ValueError, match="Unsupported LuckPerms version"):
                module.resolve_version(config.oblp_standalone_version)
