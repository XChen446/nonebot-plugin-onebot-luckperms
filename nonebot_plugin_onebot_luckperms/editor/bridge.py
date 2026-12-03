"""Bounded HTTP transport for the Java manual-code editor bridge.

Only the Java bridge talks to the official editor and applies changes. This
client does not evaluate permissions, trust signatures, or apply snapshots.
``partial`` and ``unknown`` are returned verbatim, never converted to success.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import Iterable, Mapping
from urllib.parse import unquote, urlsplit
from uuid import UUID

import aiohttp
from yarl import URL

from ..backend.models import BackendError, ContextSet

_MAX_BYTES = 2 * 1024 * 1024
_CODE = re.compile(r"[A-Za-z0-9]{1,128}\Z", re.ASCII)


class BridgeError(BackendError):
    """Bridge failure with a local, credential-free message."""


class BridgeHTTPError(BridgeError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"Editor bridge request failed (HTTP {status})")


class BridgeProtocolError(BridgeError):
    """The bridge response violated its wire contract."""


def _text(value: object, label: str, *, limit: int = 4096) -> str:
    if (not isinstance(value, str) or not value or len(value) > limit
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError(f"Invalid {label}")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"Invalid {label}") from None
    return value


def _uuid(value: object) -> str:
    try:
        if not isinstance(value, str) or len(value) != 36 or str(UUID(value)) != value.lower():
            raise ValueError
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("owner/user must be a canonical UUID string") from None


def _base_url(value: str) -> str:
    try:
        _text(value, "bridge base URL")
        if any(c.isspace() for c in value) or "\\" in value or "?" in value or "#" in value:
            raise ValueError
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or (parts.port is not None and not 1 <= parts.port <= 65535)):
            raise ValueError
        # Do not accept ambiguous encoded authorities or multiply encoded paths.
        if "%" in parts.netloc or parts.netloc.endswith(":"):
            raise ValueError
        decoded = unquote(parts.path, errors="strict")
        if ("%" in decoded or "\\" in decoded or any(c.isspace() for c in decoded)
                or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
                or any(p in (".", "..") for p in decoded.split("/"))):
            raise ValueError
        url = URL(value)
        if not url.is_absolute() or not url.host:
            raise ValueError
        return str(url).rstrip("/")
    except (ValueError, TypeError, UnicodeError):
        raise ValueError("Invalid editor bridge base URL") from None


def _scope(value: object) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError("Invalid editor scope")
    kind = value.get("type")
    if not isinstance(kind, str) or kind not in ("global", "user", "group"):
        raise ValueError("Invalid editor scope")
    if kind == "global":
        if set(value) != {"type"}:
            raise ValueError("Invalid global editor scope")
        return {"type": kind}
    if set(value) != {"type", "id"}:
        raise ValueError("Invalid editor subject scope")
    identifier = _uuid(value["id"]) if kind == "user" else _text(value["id"], "group id", limit=36)
    if kind == "group" and (any(c.isspace() for c in identifier)
                            or identifier in (".", "..") or "/" in identifier or "\\" in identifier):
        raise ValueError("Invalid editor group id")
    return {"type": kind, "id": identifier}


def _object_pairs(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _constant(value: str) -> object:
    raise ValueError("non-finite JSON number")


def _float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("non-finite JSON number")
    return result


def _json_tree(value: object) -> None:
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _json_tree(item)
    elif isinstance(value, list):
        for item in value:
            _json_tree(item)


class EditorBridgeClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 20):
        self._base_url = _base_url(base_url)
        _text(api_key, "bridge API key")
        if not api_key.isascii() or any(c.isspace() for c in api_key):
            raise ValueError("Invalid bridge API key")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be a positive finite number")
        self._api_key = api_key
        self._timeout = aiohttp.ClientTimeout(total=float(timeout))
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=self._timeout, trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                connector=aiohttp.TCPConnector(force_close=True),
            )
        self._closed = False

    async def close(self) -> None:
        self._closed = True
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    async def _request(self, method: str, path: str, payload: dict | None = None,
                       statuses: tuple[int, ...] = (200,)) -> dict:
        if self._closed:
            raise BridgeError("Editor bridge client is closed; call start explicitly to reopen")
        body = None
        if payload is not None:
            try:
                body = json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8")
                if len(body) > _MAX_BYTES:
                    raise ValueError
            except (ValueError, TypeError, UnicodeError, RecursionError):
                raise ValueError("Invalid or oversized editor bridge request") from None
        await self.start()
        session = self._session
        if session is None or session.closed:
            raise BridgeError("Editor bridge client is closed")
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self._api_key}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            # All writes are POST (non-idempotent in aiohttp); never retry them.
            # force_close also prevents replay on a stale pooled connection.
            async with session.request(method, self._base_url + path, data=body,
                                       headers=headers, allow_redirects=False) as response:
                if response.status not in statuses:
                    raise BridgeHTTPError(response.status)
                if response.content_type != "application/json":
                    raise BridgeProtocolError("Expected editor bridge JSON content type")
                if response.content_length is not None and response.content_length > _MAX_BYTES:
                    raise BridgeProtocolError("Editor bridge response exceeds size limit")
                chunks = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    chunks.extend(chunk)
                    if len(chunks) > _MAX_BYTES:
                        raise BridgeProtocolError("Editor bridge response exceeds size limit")
                try:
                    data = json.loads(chunks.decode("utf-8"), object_pairs_hook=_object_pairs,
                                      parse_constant=_constant, parse_float=_float)
                    _json_tree(data)
                    if not isinstance(data, dict):
                        raise ValueError
                except (ValueError, UnicodeError, RecursionError):
                    raise BridgeProtocolError("Invalid editor bridge JSON response") from None
                return data
        except BridgeError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            raise BridgeError("Editor bridge transport failed; write outcome may be unknown") from None

    async def health(self) -> dict:
        data = await self._request("GET", "/health")
        if (type(data.get("healthy")) is not bool or data.get("version") != "1"
                or data.get("luckPermsVersion") != "5.5.15"
                or data.get("mode") != "manual_apply_code"):
            raise BridgeProtocolError("Unsupported or invalid editor bridge health response")
        return data

    @staticmethod
    def _binding(owner: str, bot_id: str, contexts: ContextSet) -> dict:
        if not isinstance(contexts, ContextSet):
            raise ValueError("contexts must be ContextSet")
        return {"owner": _uuid(owner), "botId": _text(bot_id, "bot id"), "contexts": contexts.to_pairs()}

    async def create_session(self, owner: str, bot_id: str, contexts: ContextSet,
                             scope: Mapping, known_permissions: Iterable[str] = ()) -> dict:
        payload = self._binding(owner, bot_id, contexts)
        expected_scope = _scope(scope)
        if isinstance(known_permissions, (str, bytes, Mapping)):
            raise ValueError("known_permissions must be a collection of strings")
        permissions = [_text(permission, "known permission") for permission in known_permissions]
        payload.update(scope=expected_scope, knownPermissions=permissions)
        data = await self._request("POST", "/v1/editor/sessions", payload, statuses=(200, 201))
        try:
            session_id = _text(data["sessionId"], "session id", limit=128)
            if not _CODE.fullmatch(session_id) or data["url"] != "https://luckperms.net/editor/" + session_id:
                raise ValueError
            expiry = data["expiresAt"]
            if type(expiry) is not int or not time.time() < expiry <= 253402300799:
                raise ValueError
            if _scope(data["scope"]) != expected_scope:
                raise ValueError
            if "snapshot" in data and not isinstance(data["snapshot"], dict):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise BridgeProtocolError("Invalid editor bridge session response") from None
        return data

    async def apply(self, session_id: str, code: str, owner: str,
                    bot_id: str, contexts: ContextSet) -> dict:
        payload = self._binding(owner, bot_id, contexts)
        _text(session_id, "session id", limit=128)
        _text(code, "editor apply code", limit=128)
        if not _CODE.fullmatch(session_id) or not _CODE.fullmatch(code):
            raise ValueError("Invalid editor session id or apply code")
        payload.update(sessionId=session_id, code=code)
        data = await self._request("POST", "/v1/editor/apply", payload)
        if (not isinstance(data.get("status"), str)
                or data["status"] not in ("applied", "no_changes", "partial", "unknown")
                or ("changes" in data and (type(data["changes"]) is not int or data["changes"] < 0))
                or ("sessionId" in data and data["sessionId"] != session_id)):
            raise BridgeProtocolError("Invalid editor bridge apply response")
        return data
