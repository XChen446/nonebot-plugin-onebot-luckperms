"""Offline, immutable pins for the reviewed official LuckPerms artifacts.

Only ``latest`` is an alias, and it selects the reviewed default pinned below,
not the upstream newest release. Registry URLs, ranges, snapshots and unreviewed
releases are deliberately not version selectors. OCI layers are data sources for
individual Jars, not images to run or unpack as a filesystem.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Mapping

LATEST_COMPATIBLE = "5.5.93"
MAX_LAYER_BYTES = 64 * 1024 * 1024
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_TAR_BYTES = 128 * 1024 * 1024
# Observed on anonymous GHCR blob GET responses for the pinned manifests.
# Never forward the GHCR Authorization header to the redirected storage host.
ALLOWED_BLOB_HOSTS = frozenset({"ghcr.io", "pkg-containers.githubusercontent.com"})


@dataclass(frozen=True, slots=True)
class ArtifactPin:
    """SHA-256-pinned gzip layer and one exact regular-file tar member.

    OCI digests include ``sha256:``; the Jar ``sha256`` is bare lowercase hex.
    ``compressed_size`` is the descriptor's exact size; ``size`` is the Jar's
    exact size. Both are independently bounded by the module limits.
    """

    registry: str
    repository: str
    index_digest: str
    manifest_digest: str
    layer_digest: str
    compressed_size: int
    member: str
    sha256: str
    size: int

    def __post_init__(self) -> None:
        if self.registry != "ghcr.io" or self.repository not in {
            "luckperms/luckperms", "luckperms/rest-api",
        }:
            raise ValueError("Artifact registry/repository is not approved")
        for digest in (self.index_digest, self.manifest_digest, self.layer_digest):
            if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise ValueError("Artifact OCI digest must be lowercase SHA-256")
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("Artifact Jar hash must be lowercase SHA-256")
        if self.member not in {
            "opt/luckperms/luckperms-standalone.jar",
            "opt/luckperms/data/extensions/luckperms-rest-api-v1.jar",
        }:
            raise ValueError("Artifact tar member is not approved")
        for size, limit in ((self.compressed_size, MAX_LAYER_BYTES), (self.size, MAX_ARTIFACT_BYTES)):
            if type(size) is not int or not 0 < size <= limit:
                raise ValueError("Artifact size exceeds its allowed bounds")


@dataclass(frozen=True, slots=True)
class VersionSpec:
    """A reviewed Standalone release paired with the official REST extension."""

    version: str
    standalone: ArtifactPin
    rest: ArtifactPin


# Provenance: anonymous GHCR GET verified both index and linux/amd64 child
# digests. Non-empty config.history entries map COPY to descriptor layer 9
# (Standalone) and layer 12 (REST). The three gzip COPY layers were hashed and
# their exact regular-file members verified; all have no PAX headers. Subsequent
# mkdir/preload layers were also inspected: they add data/libs only and contain
# no Standalone replacement or whiteout. REST's COPY is the final image layer.
# Fixed official image-cache OCI blobs were used for slow anonymous storage
# responses; their compressed digests/sizes and config rootfs diff_ids matched.
# Source revisions: LP 229d4c8a1c9b764febc9a24b60e45fae961e2062;
# REST 5ca1495e522d11f17d74d823ec32b93a9716460d. No image or Jar was run.
# The Jar is architecture-neutral; this child does not select a Java runtime.
_LATEST_STANDALONE = ArtifactPin(
    registry="ghcr.io",
    repository="luckperms/luckperms",
    index_digest="sha256:0648def197801fe285f5e6724615ec6b8c041d5e30e7888ea3eb80f418e6c10b",
    manifest_digest="sha256:eb978d5b6b7fcb6f13b1badfef71baa0f104d559df9a67e7afb7af42759e1814",
    layer_digest="sha256:69b92c9dab3dd47e607dc8d1f9996a4997977674a11a61f9a626cb574c2a9dbb",
    compressed_size=23861410,
    member="opt/luckperms/luckperms-standalone.jar",
    sha256="e455d18098e3a0cc3737c22781e84cfc832e72383a2c85891a992815fda9fa32",
    size=25168329,
)
_OLD_STANDALONE = ArtifactPin(
    registry="ghcr.io",
    repository="luckperms/rest-api",
    index_digest="sha256:a8b58f31337f720ef00beb79544dcce266fa4fbf2f1b67ea17d19912c03a0ee0",
    manifest_digest="sha256:aadfba8525cbd7a0781c8cfddc0775167ec6fd88d54dfbf71b05b674e9bfa81e",
    layer_digest="sha256:0d64d774719886d70bd4281b1148d961bfd181fb08edfe9ed3f43974841f28cc",
    compressed_size=23850299,
    member="opt/luckperms/luckperms-standalone.jar",
    sha256="7ef57aae54456711a18b25aebb10fde4b3196fafb0088aea474e4fb866a98e59",
    size=25145347,
)
_REST = ArtifactPin(
    registry="ghcr.io",
    repository="luckperms/rest-api",
    index_digest="sha256:a8b58f31337f720ef00beb79544dcce266fa4fbf2f1b67ea17d19912c03a0ee0",
    manifest_digest="sha256:aadfba8525cbd7a0781c8cfddc0775167ec6fd88d54dfbf71b05b674e9bfa81e",
    layer_digest="sha256:867c66d8ba41d1e32b55f66a470e87c231d0099d35dfd6550dd256fd0ddd6de9",
    compressed_size=25047959,
    member="opt/luckperms/data/extensions/luckperms-rest-api-v1.jar",
    sha256="92cc7511459e5f660f1bc8e88e0f94555f351d368be0f863dde3bc1580db165b",
    size=27186191,
)
VERSIONS: Mapping[str, VersionSpec] = MappingProxyType({
    "5.5.93": VersionSpec("5.5.93", _LATEST_STANDALONE, _REST),
    "5.5.15": VersionSpec("5.5.15", _OLD_STANDALONE, _REST),
})


def bridge_source(version: str) -> tuple[str | None, bool]:
    """Pick the bridge build to provision for ``version``.

    Returns ``(bridge_version, degraded)``.

    A reviewed version gets its own exact bridge and must never borrow another:
    that path stays deterministic. A version discovered through ``latest`` has no
    bridge build of its own, so it borrows the newest reviewed one and runs
    degraded — the caller keeps the mismatch visible instead of hiding it.
    """
    if version in VERSIONS:
        return version, False
    if LATEST_COMPATIBLE in VERSIONS:
        return LATEST_COMPATIBLE, True
    return None, False


def resolve_version(value: str | None = None) -> VersionSpec:
    """Resolve an exact reviewed release without performing any I/O.

    None and the empty string select the reviewed default. ``latest`` is not a
    selector here: it means the newest upstream release and is resolved live by
    ``discover.resolve_latest_async``, so this offline map must reject it rather
    than quietly serving the reviewed default in its place.
    Whitespace is not normalized. Unsupported values fail before a downloader or
    process is consulted.
    """
    if value is None or value == "":
        value = LATEST_COMPATIBLE
    if not isinstance(value, str) or value not in VERSIONS:
        raise ValueError("Unsupported LuckPerms version")
    return VERSIONS[value]
