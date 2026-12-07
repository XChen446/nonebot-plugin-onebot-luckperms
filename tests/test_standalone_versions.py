"""Version selection and immutable artifact schema: no network or Jar execution."""
from dataclasses import FrozenInstanceError, fields, replace
import re
from types import MappingProxyType

import pytest

from nonebot_plugin_onebot_luckperms.standalone.versions import (
    ALLOWED_BLOB_HOSTS,
    bridge_source,
    ArtifactPin,
    LATEST_COMPATIBLE,
    MAX_ARTIFACT_BYTES,
    MAX_LAYER_BYTES,
    MAX_TAR_BYTES,
    VERSIONS,
    VersionSpec,
    resolve_version,
)


@pytest.mark.parametrize("value", [None, "", "5.5.93"])
def test_default_and_explicit_reviewed(value):
    assert LATEST_COMPATIBLE == "5.5.93"
    assert resolve_version(value) is VERSIONS["5.5.93"]


def test_latest_is_not_resolved_offline():
    """`latest` means the newest upstream release, so this offline map must not
    answer for it; discover.resolve_latest_async resolves it live instead."""
    import pytest as _pytest

    with _pytest.raises(ValueError, match="^Unsupported LuckPerms version$"):
        resolve_version("latest")


def test_legacy_version_is_explicit_and_pairs_same_rest_extension():
    old = resolve_version("5.5.15")
    new = resolve_version("5.5.93")
    assert old.version == "5.5.15"
    assert old.standalone != new.standalone
    assert old.rest is new.rest
    assert old.standalone.repository == "luckperms/rest-api"
    assert new.standalone.repository == "luckperms/luckperms"


@pytest.mark.parametrize("value", [
    "latest-compatible", "LATEST", " 5.5.93", "5.5.93 ", "\n5.5.93",
    "v5.5.93", "5.5.093", "5.5.94", "5.5", "5.5.*", ">=5.5.15",
    "5.5.15,5.5.93", "5.5.93-SNAPSHOT", "https://ghcr.io/luckperms/luckperms",
    "file:///tmp/luckperms.jar", "../5.5.93", 55593, True, [], {}, "secret-version-value", object(),
])
def test_invalid_versions_fail_offline(value, monkeypatch):
    import socket
    monkeypatch.setattr(socket, "socket", lambda *a, **k: pytest.fail("network used"))
    with pytest.raises(ValueError, match="^Unsupported LuckPerms version$"):
        resolve_version(value)


def test_schema_fields_are_stable_for_downloader():
    assert [f.name for f in fields(ArtifactPin)] == [
        "registry", "repository", "index_digest", "manifest_digest",
        "layer_digest", "compressed_size", "member", "sha256", "size",
    ]
    assert [f.name for f in fields(VersionSpec)] == ["version", "standalone", "rest"]


def test_manifests_and_selection_are_immutable():
    assert isinstance(VERSIONS, MappingProxyType)
    assert set(VERSIONS) == {"5.5.15", "5.5.93"}
    with pytest.raises(TypeError):
        VERSIONS["other"] = resolve_version()
    spec = resolve_version()
    with pytest.raises(FrozenInstanceError):
        spec.version = "other"
    with pytest.raises(FrozenInstanceError):
        spec.standalone.sha256 = "0" * 64
    assert not hasattr(spec, "__dict__")
    assert not hasattr(spec.standalone, "__dict__")


def test_all_pins_have_precise_safe_metadata():
    for version, spec in VERSIONS.items():
        assert spec.version == version
        for pin in (spec.standalone, spec.rest):
            assert pin.registry == "ghcr.io"
            assert pin.repository in {"luckperms/luckperms", "luckperms/rest-api"}
            for digest in (pin.index_digest, pin.manifest_digest, pin.layer_digest):
                assert re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            assert re.fullmatch(r"[0-9a-f]{64}", pin.sha256)
            assert 0 < pin.compressed_size <= MAX_LAYER_BYTES
            assert 0 < pin.size <= MAX_ARTIFACT_BYTES <= MAX_TAR_BYTES
            assert pin.member in {
                "opt/luckperms/luckperms-standalone.jar",
                "opt/luckperms/data/extensions/luckperms-rest-api-v1.jar",
            }
            assert ".." not in pin.member.split("/")
            assert not pin.member.startswith("/")
    assert ALLOWED_BLOB_HOSTS == frozenset({"ghcr.io", "pkg-containers.githubusercontent.com"})


def test_known_artifact_hashes_are_not_interchangeable():
    new = resolve_version("5.5.93")
    old = resolve_version("5.5.15")
    assert new.standalone.sha256 == "e455d18098e3a0cc3737c22781e84cfc832e72383a2c85891a992815fda9fa32"
    assert old.standalone.sha256 == "7ef57aae54456711a18b25aebb10fde4b3196fafb0088aea474e4fb866a98e59"
    assert new.rest.sha256 == "92cc7511459e5f660f1bc8e88e0f94555f351d368be0f863dde3bc1580db165b"
    assert len({new.standalone.sha256, old.standalone.sha256, new.rest.sha256}) == 3


def test_official_copy_layers_are_pinned_not_mutable_tags_or_base_layers():
    new = resolve_version("5.5.93").standalone
    old = resolve_version("5.5.15").standalone
    rest = resolve_version().rest
    assert (new.layer_digest, new.compressed_size, new.size) == (
        "sha256:69b92c9dab3dd47e607dc8d1f9996a4997977674a11a61f9a626cb574c2a9dbb",
        23861410, 25168329,
    )
    assert old.layer_digest == "sha256:0d64d774719886d70bd4281b1148d961bfd181fb08edfe9ed3f43974841f28cc"
    assert old.compressed_size == 23850299
    assert rest.layer_digest == "sha256:867c66d8ba41d1e32b55f66a470e87c231d0099d35dfd6550dd256fd0ddd6de9"
    assert rest.compressed_size == 25047959
    assert rest.size == 27186191
    assert old.index_digest == rest.index_digest
    assert old.manifest_digest == rest.manifest_digest


def test_invalid_pin_metadata_is_rejected():
    pin = resolve_version().standalone
    for changes in (
        {"registry": "evil.invalid"}, {"repository": "../evil"},
        {"index_digest": "sha256:" + "0" * 63}, {"manifest_digest": "SHA256:" + "0" * 64},
        {"layer_digest": "https://example.invalid/layer"}, {"sha256": "0" * 63},
        {"member": "../luckperms.jar"}, {"member": "/opt/luckperms.jar"},
        {"compressed_size": 0}, {"compressed_size": MAX_LAYER_BYTES + 1},
        {"size": -1}, {"size": MAX_ARTIFACT_BYTES + 1}, {"size": True},
    ):
        with pytest.raises(ValueError):
            replace(pin, **changes)


def test_bridge_source_keeps_reviewed_versions_exact():
    """A pinned version must never borrow another bridge build."""
    for version in VERSIONS:
        assert bridge_source(version) == (version, False)


def test_bridge_source_falls_back_only_for_unreviewed_versions():
    """A `latest`-discovered version has no bridge of its own; borrow and degrade."""
    assert "5.5.94" not in VERSIONS
    assert bridge_source("5.5.94") == (LATEST_COMPATIBLE, True)


def test_bridge_source_fallback_is_the_newest_reviewed_build():
    source, degraded = bridge_source("6.0.0")
    assert degraded is True and source in VERSIONS
    assert source == LATEST_COMPATIBLE
