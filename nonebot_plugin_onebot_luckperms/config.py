import math
from typing import Literal

from pydantic import BaseModel, Field, validator


class OBLPConfig(BaseModel):
    """Connection to the sole official LuckPerms REST backend."""

    oblp_rest_url: str = "http://127.0.0.1:8080"
    oblp_rest_api_key: str = Field(default="", repr=False)
    oblp_request_timeout: float = Field(default=10.0, gt=0, le=120)
    oblp_context_timeout: float = Field(default=5.0, gt=0, le=120)
    oblp_editor_bridge_url: str = ""
    oblp_editor_bridge_key: str = Field(default="", repr=False)
    oblp_editor_timeout: float = Field(default=30.0, gt=0, le=120)

    # Default to the self-provisioned backend: the audience is QQ group bots, not
    # deployments that already run a LuckPerms service. external stays available
    # for an existing service, or for sharing one dataset with a MC server.
    oblp_backend_mode: Literal["external", "managed"] = "managed"
    # Resolve selectors at managed startup only; external versions are opaque.
    oblp_standalone_version: str | None = "5.5.93"
    # Storage paths come from nonebot-plugin-localstore; this plugin exposes no
    # path settings of its own. Use LOCALSTORE_DATA_DIR / LOCALSTORE_CACHE_DIR or
    # the per-plugin LOCALSTORE_PLUGIN_*_DIR maps to relocate them.
    oblp_java_command: str = "java"
    oblp_standalone_startup_timeout: float = Field(default=60.0, gt=0, le=300)
    oblp_standalone_shutdown_timeout: float = Field(default=10.0, gt=0, le=60)
    # Byte transport only for official OCI artifacts. Digests stay pinned locally,
    # so a mirror cannot influence what is accepted.
    oblp_artifact_mirror: str = ""

    @validator(
        "oblp_standalone_startup_timeout",
        "oblp_standalone_shutdown_timeout",
        pre=True,
    )
    def _finite_managed_timeout(cls, value):
        # Keep numeric environment strings, but not bool -> 1 or NaN/Infinity.
        if isinstance(value, bool):
            raise ValueError("Managed timeout must be a finite number, not a boolean")
        try:
            finite = math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Managed timeout must be a finite number") from None
        if not finite:
            raise ValueError("Managed timeout must be a finite number")
        return value

    @validator("oblp_standalone_version", pre=True)
    def _version_selector_type(cls, value):
        if value is not None and not isinstance(value, str):
            raise ValueError("Version selector must be a string or None")
        return value

    @validator("oblp_java_command", pre=True)
    def _managed_strings(cls, value):
        # Pydantic 1 otherwise coerces integers/bools to str unlike Pydantic 2.
        if not isinstance(value, str):
            raise ValueError("Managed setting must be a string")
        return value

    @validator("oblp_artifact_mirror", pre=True)
    def _mirror_origin(cls, value):
        # Accept only a bare https origin. Credentials, paths and query strings
        # would silently widen the transport beyond a mirror.
        if not isinstance(value, str):
            raise ValueError("Artifact mirror must be a string")
        value = value.strip()
        if not value:
            return ""
        from urllib.parse import urlsplit

        try:
            parsed = urlsplit(value)
        except ValueError:
            raise ValueError("Artifact mirror must be an https origin") from None
        if (parsed.scheme != "https" or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment):
            raise ValueError("Artifact mirror must be an https origin")
        return "https://" + parsed.hostname
