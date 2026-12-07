"""Discovery for the ``latest`` selector: shape validation and snapshot reuse.

No test here reaches the network. The live end-to-end path was verified against
the real registry: a discovered 5.5.93 reproduced every reviewed pin field.
"""
import json

import pytest

from nonebot_plugin_onebot_luckperms.standalone import discover
from nonebot_plugin_onebot_luckperms.standalone.versions import (
    ArtifactPin,
    LATEST_COMPATIBLE,
    VersionSpec,
    resolve_version,
)


def pin(member, sha256="a" * 64, size=1024):
    return ArtifactPin(
        registry="ghcr.io", repository="luckperms/luckperms",
        index_digest="sha256:" + "b" * 64, manifest_digest="sha256:" + "c" * 64,
        layer_digest="sha256:" + "d" * 64, compressed_size=512,
        member=member, sha256=sha256, size=size)


def spec(version="5.5.94"):
    return VersionSpec(version, pin(discover.STANDALONE_MEMBER), pin(discover.REST_MEMBER))


def test_is_latest_is_exact():
    assert discover.is_latest("latest") is True
    for value in (None, "", "Latest", "LATEST", " latest", "latest-compatible", "5.5.93"):
        assert discover.is_latest(value) is False


@pytest.mark.parametrize("value", [
    "5.5", "v5.5.93", "5.5.93-SNAPSHOT", "5.5.093", "latest", None, 55593, True,
    "5.5.93 ", "01.2.3", "5.5.93.1", "secret-value",
])
def test_semver_rejects_everything_but_exact_triples(value):
    with pytest.raises(discover.DiscoveryError):
        discover._semver(value)


@pytest.mark.parametrize("value", [
    "abc", "229d4c8a1c9b764febc9a24b60e45fae961e206", "z" * 40, None, 1, "",
])
def test_revision_requires_forty_lowercase_hex(value):
    with pytest.raises(discover.DiscoveryError):
        discover._revision(value)


@pytest.mark.parametrize("value", [
    "sha256:" + "A" * 64, "sha256:short", "e455d1" + "0" * 58, None, 5, "",
])
def test_oci_digest_requires_prefixed_lowercase_sha256(value):
    with pytest.raises(discover.DiscoveryError):
        discover._oci_digest(value)


def test_json_object_rejects_duplicates_nan_and_non_objects():
    with pytest.raises(discover.DiscoveryError):
        discover._json_object(b'{"a":1,"a":2}')
    with pytest.raises(discover.DiscoveryError):
        discover._json_object(b'{"a":NaN}')
    with pytest.raises(discover.DiscoveryError):
        discover._json_object(b'[1,2]')
    assert discover._json_object(b'{"a":1}') == {"a": 1}


def test_snapshot_roundtrip_preserves_every_field(tmp_path):
    original = spec()
    discover.save_snapshot(tmp_path, original)
    assert discover.load_snapshot(tmp_path) == original


def test_snapshot_refuses_tampered_pin(tmp_path):
    discover.save_snapshot(tmp_path, spec())
    target = discover.snapshot_path(tmp_path)
    data = json.loads(target.read_text(encoding="utf-8"))
    data["standalone"]["sha256"] = "not-a-hash"
    target.write_text(json.dumps(data), encoding="utf-8")
    # ArtifactPin revalidates on construction, so a rewritten snapshot is dropped
    # rather than accepted as a weaker pin.
    assert discover.load_snapshot(tmp_path) is None


def test_snapshot_missing_or_malformed_is_absent_not_an_error(tmp_path):
    assert discover.load_snapshot(tmp_path) is None
    discover.snapshot_path(tmp_path).write_text("{not json", encoding="utf-8")
    assert discover.load_snapshot(tmp_path) is None


def test_latest_never_resolves_through_the_reviewed_map():
    """The reviewed map must not answer for latest, or latest would silently
    keep serving 5.5.93 and the selector would mean nothing."""
    with pytest.raises(ValueError, match="^Unsupported LuckPerms version$"):
        resolve_version("latest")


def test_reviewed_default_still_resolves_offline():
    assert resolve_version(None) is resolve_version("") is resolve_version(LATEST_COMPATIBLE)
