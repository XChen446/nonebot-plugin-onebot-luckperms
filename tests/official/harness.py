"""Local-only test governance. Never provisions a runtime or reads app config.

OBLP_INTEGRATION_ALLOW_WRITES=1 is the common write authorization; suite flags
remain additional opt-ins. OBLP_REQUIRE_REAL_TESTS=1 (or the compatible alias
OBLP_OFFICIAL_REQUIRED=1) turns missing settings into
an error (a skipped integration is not evidence of success). No secrets, remote
payloads or exception bodies belong in diagnostics.

Page probes must use a bounded PageSessionLease and call cleanup explicitly;
closing an HTTP client is NOT remote session revocation. The bridge has no
session-delete endpoint: owner deletion withdraws fresh permissions, while the
remote session itself remains subject to its server TTL.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

import pytest


class MissingOfficialEnvironment(RuntimeError):
    pass


class UnsafeOfficialTarget(RuntimeError):
    pass


class CleanupResidualError(AssertionError):
    pass


class PublicServiceBlocked(RuntimeError):
    """Only an observed, narrowly allowed official public HTTP status.

    This carries no request, response, URL, token, or write-outcome payload.
    Callers must raise it after releasing the exact public POST response.
    """

    def __init__(self, status):
        if type(status) is not int or status not in {429, 502, 503, 504}:
            raise ValueError("Invalid public service blocked status")
        self.http_status = status
        self.reason = "PUBLIC_RATE_LIMIT_429" if status == 429 else "PUBLIC_SERVICE_UNAVAILABLE"
        super().__init__("Official public service blocked")

    @property
    def evidence(self):
        return {"reason": self.reason, "http_status": self.http_status}


def configuration(suite_flag=None, *, editor=False, env=None, required=None):
    env = os.environ if env is None else env
    required = (env.get("OBLP_REQUIRE_REAL_TESTS") == "1" or env.get("OBLP_OFFICIAL_REQUIRED") == "1") if required is None else required
    names = ["OBLP_INTEGRATION_URL", "OBLP_INTEGRATION_API_KEY"]
    flags = ["OBLP_INTEGRATION_ALLOW_WRITES"]
    if suite_flag and suite_flag not in flags:
        flags.append(suite_flag)
    if editor:
        names += ["OBLP_EDITOR_INTEGRATION_URL", "OBLP_EDITOR_INTEGRATION_KEY"]
    # Validate supplied targets even when authorization/credentials are missing.
    for name, port in ((names[0], 18080), *(([(names[2], 18081)]) if editor else [])):
        value = env.get(name, "").strip()
        if not value:
            continue
        try:
            url = urlsplit(value)
            safe = (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
                    and url.port == port and url.username is None and url.password is None
                    and url.path in {"", "/"} and not url.query and not url.fragment
                    and not any(c.isspace() for c in value) and "\\" not in value)
        except (ValueError, TypeError):
            safe = False
        if not safe:
            raise UnsafeOfficialTarget("Official tests require loopback HTTP REST:18080 / bridge:18081")
    missing = [n for n in names if not env.get(n, "").strip()]
    missing += [n for n in flags if env.get(n) != "1"]
    if missing:
        message = "Official integration NOT verified; missing settings/authorization: " + ", ".join(missing)
        if required:
            raise MissingOfficialEnvironment(message)
        pytest.skip(message)
    return {name: env[name].strip() for name in names}


@dataclass
class EntityLedger:
    """Register exact owned entities BEFORE uncertain writes; no enumeration."""
    users: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    _cleaned: bool = False

    def user(self):
        return self.track_user(str(uuid4()))

    def track_user(self, subject):
        # Used also for UUIDs derived from fresh random OneBot IDs.
        from uuid import UUID
        if str(UUID(subject)) != subject:
            raise ValueError("Cleanup requires a canonical owned UUID")
        if subject not in self.users:
            self.users.append(subject)
        return subject

    def group(self, prefix="oblp"):
        return self.track_group(prefix + uuid4().hex[:20])

    def track_group(self, name):
        if not re.fullmatch(r"oblp[a-z0-9]{1,32}", name) or name == "default":
            raise ValueError("Cleanup requires an exact random oblp group")
        if name not in self.groups:
            self.groups.append(name)
        return name

    def track_reserved_group(self, name):
        # Only the builtin test may register this after an official absence probe.
        if name != "_oblp_builtin_envsuperusers":
            raise ValueError("Not the managed builtin group")
        if name not in self.groups:
            self.groups.append(name)
        return name

    async def cleanup(self, rest, *, closers=()):
        failures = []
        # Never let a failed user deletion skip groups or client shutdown.
        for kind, subjects in (("user", self.users), ("group", list(reversed(self.groups)))):
            for subject in tuple(subjects):
                try:
                    await getattr(rest, "delete_" + kind)(subject)
                except Exception as error:
                    # 404 proves absent; all other errors are residual, never print body.
                    from nonebot_plugin_onebot_luckperms.backend import BackendHTTPError
                    if not (isinstance(error, BackendHTTPError) and error.status == 404):
                        failures.append(f"{kind} {subject}: {type(error).__name__}")
                        continue
                subjects_live = self.users if kind == "user" else self.groups
                subjects_live.remove(subject)
        for label, close in closers:
            try:
                await close()
            except Exception as error:
                failures.append(f"close {label}: {type(error).__name__}")
        self._cleaned = not self.users and not self.groups and not failures
        if failures:
            raise CleanupResidualError("Official cleanup residual/failure: " + "; ".join(failures)) from None


@asynccontextmanager
async def isolated_clients(suite_flag, *, editor=True):
    settings = configuration(suite_flag, editor=editor)
    from nonebot_plugin_onebot_luckperms.backend import LuckPermsClient
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
    ledger = EntityLedger()
    rest = LuckPermsClient(settings["OBLP_INTEGRATION_URL"], settings["OBLP_INTEGRATION_API_KEY"])
    bridge = None
    try:
        if editor:
            bridge = EditorBridgeClient(settings["OBLP_EDITOR_INTEGRATION_URL"],
                                        settings["OBLP_EDITOR_INTEGRATION_KEY"], timeout=60)
        yield rest, bridge, ledger
    finally:
        closers = ([("bridge", bridge.close)] if bridge is not None else []) + [("REST", rest.close)]
        await ledger.cleanup(rest, closers=closers)


@dataclass
class PageSessionLease:
    """In-memory retained page scope, explicitly cleaned before scope exit.

    The caller supplies an exact-entity cleanup callback (e.g. ledger.cleanup).
    No session/key/payload is printed or persisted. This contract can be used by
    a future managed runtime without creating or stopping containers here.
    """
    session: dict = field(repr=False)
    cleanup_callback: object = field(repr=False)
    cleaned: bool = False

    async def cleanup(self):
        await self.cleanup_callback()
        self.cleaned = True
        self.session.clear()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if not self.cleaned:
            try:
                await self.cleanup()
            finally:
                raise CleanupResidualError("Retained page session requires explicit cleanup before scope exit") from None
