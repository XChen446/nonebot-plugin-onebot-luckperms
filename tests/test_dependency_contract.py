"""Offline dependency contract; locks are resolver outputs, not consumer pins."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import sys

import pytest
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]


def lock_entries(path):
    """Parse logical requirements, preserving PEP 508 markers and all hashes."""
    text = path.read_text(encoding="utf-8")
    logical = text.replace("\\\n", " ")
    entries = []
    for line in logical.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = re.split(r"\s+--hash=", line)
        requirement = Requirement(parts[0].strip())
        hashes = parts[1:]
        assert hashes and all(re.fullmatch(r"sha256:[0-9a-f]{64}", h.strip()) for h in hashes)
        specs = list(requirement.specifier)
        assert len(specs) == 1 and specs[0].operator == "==" and "*" not in specs[0].version
        assert requirement.url is None
        entries.append((requirement, specs[0].version))
    return entries


def selected(entries, python, platform="linux"):
    env = default_environment()
    env.update(python_version=python, python_full_version=python + ".21",
               sys_platform=platform, os_name="nt" if platform == "win32" else "posix",
               platform_system="Windows" if platform == "win32" else "Linux",
               platform_machine="AMD64" if platform == "win32" else "x86_64",
               implementation_name="cpython", platform_python_implementation="CPython", extra="")
    result = {}
    for req, version in entries:
        if req.marker is None or req.marker.evaluate(env):
            name = canonicalize_name(req.name)
            assert name not in result, f"overlapping lock markers: {name} on {python}/{platform}"
            result[name] = version
    return result


@pytest.mark.parametrize("major,python", [(1,"3.10"), (2,"3.10"), (2,"3.11"), (2,"3.12"), (2,"3.13"), (2,"3.14"), (2,"3.15")])
@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_complete_exact_hash_lock_for_legal_matrix(major, python, platform):
    entries = lock_entries(ROOT / "requirements" / f"ci-pydantic{major}.txt")
    resolved = selected(entries, python, platform)
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for value in metadata["project"]["dependencies"] + metadata["project"]["optional-dependencies"]["test"] + metadata["build-system"]["requires"]:
        req = Requirement(value)
        assert resolved[canonicalize_name(req.name)] in req.specifier
    assert resolved["pydantic"].split(".")[0] == str(major)
    for tool in ("pip", "setuptools", "build", "wheel", "twine", "uv", "pytest", "pytest-asyncio"):
        assert tool in resolved
    assert {name: resolved[name] for name in ("pip", "setuptools", "build", "wheel", "twine", "uv")} == {
        "pip": "26.3", "setuptools": "84.2.1", "build": "1.6.1",
        "wheel": "0.48.0", "twine": "7.0.0", "uv": "0.12.10",
    }
    assert ("async-timeout" in resolved) == (python == "3.10")
    assert ("tomli" in resolved) == (python == "3.10")
    assert ("pydantic-core" in resolved) == (major == 2)


def test_consumer_metadata_is_not_ci_exact_pins():
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = {canonicalize_name(Requirement(value).name): Requirement(value) for value in metadata["project"]["dependencies"]}
    assert all(not any(s.operator in ("==", "===") for s in req.specifier) for req in deps.values())
    for name, rejected in (("nonebot2", "3"), ("nonebot-adapter-onebot", "3"), ("pydantic", "3"), ("aiohttp", "4"), ("java-utilities", "1")):
        assert rejected not in deps[name].specifier
    assert "1.10.27" in deps["pydantic"].specifier and "2.14.4" in deps["pydantic"].specifier
    java_utilities = deps["java-utilities"]
    assert java_utilities.marker is None
    assert str(java_utilities.specifier) == "<1,>=0.3.0"
    assert "0.3.0" in java_utilities.specifier and "0.2.99" not in java_utilities.specifier


@pytest.mark.parametrize("major", [1, 2])
def test_java_utilities_lock_is_universal_and_uses_official_artifact_hashes(major):
    path = ROOT / "requirements" / f"ci-pydantic{major}.txt"
    entries = [(req, version) for req, version in lock_entries(path)
               if canonicalize_name(req.name) == "java-utilities"]
    assert len(entries) == 1
    requirement, version = entries[0]
    assert version == "0.3.0" and requirement.marker is None
    logical = path.read_text(encoding="utf-8").replace("\\\n", " ")
    line = next(line for line in logical.splitlines() if line.startswith("java-utilities=="))
    hashes = re.findall(r"--hash=sha256:([0-9a-f]{64})", line)
    # Published wheel and sdist: https://pypi.org/pypi/java-utilities/0.3.0/json
    assert len(hashes) == 2 and set(hashes) == {
        "e52414c3366556cd5401b924cd2aebdad98b93a4234db4072ab26b8139320617",
        "4d90e27f284f0ca1a9da9eb9a504e67c94af46e6d27a6cae0e933732ad9a4b5b",
    }


def test_probe_lock_has_no_plugin_or_release_tool_dependencies():
    values = selected(lock_entries(ROOT / "requirements/ci-probe.txt"), "3.13")
    assert "aiohttp" in values and "pip" in values
    assert not set(values).intersection({"nonebot2", "pydantic", "twine", "build", "setuptools", "java-utilities"})


def test_locks_never_embed_index_credentials_or_local_paths():
    for name in ("ci-pydantic1.txt", "ci-pydantic2.txt", "ci-probe.txt"):
        text = (ROOT / "requirements" / name).read_text(encoding="utf-8")
        assert "uv pip compile" in text and "--universal" in text and "--generate-hashes" in text
        for line in text.splitlines():
            if not line.lstrip().startswith("#"):
                assert "https://" not in line and "http://" not in line and "file:" not in line and "D:" not in line


def load_installed_script():
    spec = importlib.util.spec_from_file_location("dependency_installed_script", ROOT / "scripts/test-installed.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_wheel_lock_installs_hashed_then_nodeps_and_checks(monkeypatch, tmp_path):
    module = load_installed_script()
    wheel = tmp_path / "plugin.whl"
    wheel.touch()
    lock = ROOT / "requirements/ci-pydantic2.txt"
    calls = []
    monkeypatch.setattr(module, "run", lambda command, **kwargs: calls.append([str(p) for p in command]))
    monkeypatch.setattr(module.venv.EnvBuilder, "create", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["test-installed.py", "--wheel", str(wheel), "--lock", str(lock)])
    module.main()
    installs = [call for call in calls if "install" in call]
    assert len(installs) == 2
    assert "--require-hashes" in installs[0] and "--only-binary=:all:" in installs[0]
    assert installs[0][-2:] == ["-r", str(lock)]
    assert "--no-deps" in installs[1] and installs[1][-1] == str(wheel)
    assert not any("pydantic>=" in arg for call in installs for arg in call)
    assert any(call[-2:] == ["pip", "check"] for call in calls)
    assert not any("Requirement(sys.argv[1])" in arg for call in calls for arg in call)


def test_explicit_pydantic_in_lock_mode_is_assertion_only(monkeypatch, tmp_path):
    module = load_installed_script()
    wheel = tmp_path / "plugin.whl"
    wheel.touch()
    calls = []
    monkeypatch.setattr(module, "run", lambda command, **kwargs: calls.append([str(p) for p in command]))
    monkeypatch.setattr(module.venv.EnvBuilder, "create", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["test-installed.py", "--wheel", str(wheel), "--lock",
        str(ROOT / "requirements/ci-pydantic1.txt"), "--pydantic", "pydantic>=1.10.17,<2"])
    module.main()
    assert any("Requirement(sys.argv[1])" in arg for call in calls for arg in call)
    assert not any("pydantic>=" in arg for call in calls if "install" in call for arg in call)


def test_missing_wheel_lock_fails_before_build_or_install(monkeypatch, tmp_path):
    module = load_installed_script()
    monkeypatch.setattr(sys, "argv", ["test-installed.py", "--lock", str(tmp_path / "missing.txt")])
    monkeypatch.setattr(module, "run", lambda *args, **kwargs: pytest.fail("must not install"))
    with pytest.raises(SystemExit):
        module.main()
