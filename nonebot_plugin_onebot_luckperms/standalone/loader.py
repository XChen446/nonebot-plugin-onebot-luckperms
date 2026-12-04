"""Validate the bundled, plugin-owned bridge before any official download.

Only the parent build/package step supplies resources/bridges.json and JARs.
This loader never fetches or packages the official LuckPerms engine.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from importlib import resources
import io
import json
import re
import stat
import zipfile


class BridgeResourceError(RuntimeError):
    """Missing or invalid bundled exact-version bridge (no payload in errors)."""


@dataclass(frozen=True)
class BridgeResource:
    filename: str
    sha256: str
    content: bytes


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _validate_jar(raw: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as jar:
            entries = jar.infolist()
            names = [entry.filename for entry in entries]
            if len(entries) > 2000 or len(names) != len(set(names)):
                raise ValueError
            required = {
                "extension.json",
                "org/oblp/editorbridge/EditorBridgeExtension.class",
                "org/oblp/editorbridge/LpProfile.class",
                "org/oblp/editorbridge/BridgeServer.class",
            }
            if not required.issubset(names) or sum(e.file_size for e in entries) > 32 * 1024 * 1024:
                raise ValueError
            for entry in entries:
                name = entry.filename.rstrip("/")
                mode = entry.external_attr >> 16
                if (not name or name.startswith("/") or "\\" in name or ":" in name
                        or any(p in ("", ".", "..") for p in name.split("/"))
                        or any(ord(c) < 32 for c in name)
                        or stat.S_ISLNK(mode) or entry.flag_bits & 1
                        or name.startswith(("me/lucko/", "net/luckperms/"))
                        or name.lower().endswith((".jar", ".jarinjar"))):
                    raise ValueError
            if jar.testzip() is not None:
                raise ValueError
            descriptor = jar.read("extension.json")
            if len(descriptor) > 4096 or json.loads(descriptor, object_pairs_hook=_pairs) != {
                "class": "org.oblp.editorbridge.EditorBridgeExtension"
            }:
                raise ValueError
    except (ValueError, OSError, zipfile.BadZipFile, RuntimeError, UnicodeError, NotImplementedError):
        raise BridgeResourceError("Bundled bridge JAR is invalid or contains LuckPerms") from None


def load_bridge_resource(version: str) -> BridgeResource:
    """Read exact bundled profile, verify its hash and bounded ZIP contents."""
    try:
        if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError
        root = resources.files("nonebot_plugin_onebot_luckperms.standalone").joinpath("resources")
        with root.joinpath("bridges.json").open("rb") as stream:
            manifest = stream.read(64 * 1024 + 1)
        if len(manifest) > 64 * 1024:
            raise ValueError
        obj = json.loads(manifest, object_pairs_hook=_pairs)
        if not isinstance(obj, dict) or set(obj) != {"schema", "profiles"} or type(obj["schema"]) is not int or obj["schema"] != 1:
            raise ValueError
        profiles = obj["profiles"]
        if not isinstance(profiles, dict):
            raise ValueError
        profile = profiles.get(version)
        if not isinstance(profile, dict) or set(profile) != {"file", "sha256"}:
            raise ValueError
        filename, digest = profile["file"], profile["sha256"]
        if filename != "editor-bridge-lp-" + version + ".jar" or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError
        with root.joinpath(filename).open("rb") as stream:
            raw = stream.read(8 * 1024 * 1024 + 1)
        if not 0 < len(raw) <= 8 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError, KeyError, AttributeError):
        raise BridgeResourceError("Bundled bridge profile is missing or failed integrity validation") from None
    _validate_jar(raw)
    return BridgeResource(filename, digest, raw)
