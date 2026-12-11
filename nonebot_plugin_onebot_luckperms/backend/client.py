"""aiohttp transport for LuckPerms/rest-api at 5ca1495e522d11f17d74d823ec32b93a9716460d.

All checks and persistence are delegated to the official server. This module
never evaluates inheritance, expiry or permissions and never caches results.
"""
from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Iterable
from dataclasses import replace
from functools import wraps

from ..faults import Fault
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

import aiohttp
from yarl import URL

from .models import (
    ACTION_TARGET_TYPES, ActionQuery, BackendError, BackendHTTPError, BackendProtocolError,
    ContextSet, PermissionDecision, PermissionNode, QueryOptions, SearchQuery, _text,
)

MERGE_STRATEGIES = frozenset(("none", "add_new_duration_to_existing", "replace_existing_if_duration_longer"))
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def _json_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _json_constant(value: str) -> object:
    raise ValueError("non-finite JSON number")


def _base_url(value: str) -> str:
    try:
        _text(value, "base URL")
        if any(c.isspace() for c in value) or "\\" in value:
            raise ValueError
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError
        if parsed.query or parsed.fragment or "?" in value or "#" in value:
            raise ValueError
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            raise ValueError
        decoded = unquote(parsed.path)
        if "\\" in decoded or any(p in (".", "..") for p in decoded.split("/")) or any(ord(c) < 32 or ord(c) == 127 for c in decoded):
            raise ValueError
        url = URL(value)
        if not url.is_absolute() or not url.host:
            raise ValueError
        return str(url).rstrip("/")
    except (ValueError, TypeError, UnicodeError):
        raise ValueError("Invalid LuckPerms REST base URL") from None


def _uuid(value: str) -> str:
    try:
        if not isinstance(value, str) or str(UUID(value)) != value.lower() or len(value) != 36:
            raise ValueError
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("subject must be a canonical UUID string") from None


def _name(value: str) -> str:
    _text(value, "name")
    if len(value) > 36 or any(c.isspace() for c in value):
        raise ValueError("name must have at most 36 characters and no whitespace")
    if value in (".", "..") or "/" in value or "\\" in value:
        raise ValueError("name must be a single safe path segment")
    return value


def _subject(kind: str, subject_id: str) -> str:
    if kind == "user":
        identifier = _uuid(subject_id)
    elif kind == "group":
        identifier = _name(subject_id)
    else:
        raise ValueError("subject kind must be user or group")
    return f"/{kind}/{quote(identifier, safe='')}"


def _node_payloads(nodes: Iterable[PermissionNode]) -> list[dict]:
    if isinstance(nodes, (str, bytes, dict)):
        raise ValueError("nodes must be a collection of PermissionNode")
    result = list(nodes)
    if any(not isinstance(node, PermissionNode) for node in result):
        raise ValueError("nodes must contain PermissionNode only")
    return [node.to_payload() for node in result]


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise BackendProtocolError("Expected LuckPerms JSON object")
    return value


def _nodes(value: object) -> list[PermissionNode]:
    if not isinstance(value, list):
        raise BackendProtocolError("Expected LuckPerms node array")
    return [PermissionNode.from_payload(node) for node in value]


def _entity(value: object, kind: str) -> dict:
    data = _object(value)
    try:
        if kind == "user":
            _uuid(data["uniqueId"])
        else:
            _name(data["name"])
        _nodes(data["nodes"])
        metadata = _object(data["metadata"])
        _object(metadata["meta"])
    except (KeyError, TypeError, ValueError):
        raise BackendProtocolError("Invalid LuckPerms entity response") from None
    return data


def _names(value: object, *, users: bool = False) -> list:
    if not isinstance(value, list):
        raise BackendProtocolError("Expected LuckPerms JSON array")
    try:
        for name in value:
            (_uuid if users else _name)(name)
    except (TypeError, ValueError):
        raise BackendProtocolError("Invalid LuckPerms identifier array") from None
    return value


def _track(value: object) -> dict:
    data = _object(value)
    try:
        _name(data["name"])
        _names(data["groups"])
    except (KeyError, TypeError, ValueError):
        raise BackendProtocolError("Invalid LuckPerms track response") from None
    return data


def _search_params(query: SearchQuery) -> dict:
    if not isinstance(query, SearchQuery):
        raise ValueError("query must be SearchQuery")
    params = query.to_params()
    if "group" in params:
        # Official SearchRequest.parse turns this into NodeMatcher.key("group."
        # + group) by raw concatenation, so the name must stay one safe segment.
        params["group"] = _name(params["group"])
    return params


def _user_search_results(value: object) -> list:
    if not isinstance(value, list):
        raise BackendProtocolError("Invalid LuckPerms search response")
    try:
        for result in value:
            _object(result)
            _uuid(result["uniqueId"])
            _nodes(result["results"])
    except (KeyError, TypeError, ValueError):
        raise BackendProtocolError("Invalid LuckPerms search response") from None
    return value


def _group_search_results(value: object) -> list:
    if not isinstance(value, list):
        raise BackendProtocolError("Invalid LuckPerms group search response")
    try:
        for result in value:
            _object(result)
            _name(result["name"])
            _nodes(result["results"])
    except (KeyError, TypeError, ValueError):
        raise BackendProtocolError("Invalid LuckPerms group search response") from None
    return value


def _action_params(query: ActionQuery) -> dict:
    if not isinstance(query, ActionQuery):
        raise ValueError("query must be ActionQuery")
    params = query.to_params()
    for key in ("source", "user"):
        if key in params:
            # Official parseUuid deserializes the raw query value, so a malformed
            # id would surface as a 400 from the server instead of a local error.
            params[key] = _uuid(params[key])
    for key in ("group", "track"):
        if key in params:
            params[key] = _name(params[key])
    if "search" in params:
        params["search"] = _text(params["search"], "action search filter")
    return params


def _label(value: object, name: str) -> str:
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"{name} must be a string without control characters")
    return value


def _metadata(value: object) -> dict:
    """Resolved CachedMetaData: prefix, suffix, primaryGroup and the meta map."""
    data = _object(value)
    try:
        meta = data["meta"]
        if not isinstance(meta, dict):
            raise ValueError
        for key, item in meta.items():
            _text(key, "meta key")
            _label(item, "meta value")
        for field in ("prefix", "suffix"):
            if field in data:
                _label(data[field], field)
        if "primaryGroup" in data:
            _text(data["primaryGroup"], "primary group")
    except (KeyError, TypeError, ValueError):
        raise BackendProtocolError("Invalid LuckPerms metadata response") from None
    return data


def _action_entry(value: object) -> dict:
    data = _object(value)
    try:
        source, target = _object(data["source"]), _object(data["target"])
        _uuid(source["uniqueId"])
        _text(source["name"], "action source name")
        _label(target["name"], "action target name")
        if target["type"] not in ACTION_TARGET_TYPES:
            raise ValueError
        if "uniqueId" in target:
            _uuid(target["uniqueId"])
        _text(data["description"], "action description")
        if "timestamp" in data and (type(data["timestamp"]) is not int or data["timestamp"] <= 0):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise BackendProtocolError("Invalid LuckPerms action log entry") from None
    return data


def _actions(value: object) -> dict:
    data = _object(value)
    entries, total = data.get("entries"), data.get("overallSize")
    if not isinstance(entries, list) or type(total) is not int or total < 0:
        raise BackendProtocolError("Invalid LuckPerms action log response")
    for entry in entries:
        _action_entry(entry)
    return data


class LuckPermsClient:
    def __init__(self, base_url: str, api_key: str | None = None, timeout: float = 10.0):
        self._base_url = _base_url(base_url)
        if api_key is not None:
            _text(api_key, "API key")
            if any(c.isspace() for c in api_key) or not api_key.isascii():
                raise ValueError("API key must be an ASCII token without whitespace")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number")
        self._api_key = api_key
        self._timeout = aiohttp.ClientTimeout(total=float(timeout))
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=self._timeout, trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                connector=aiohttp.TCPConnector(force_close=True),
            )
            # aiohttp otherwise transparently replays PUT/DELETE after connection
            # loss. Official writes are not safely replayable; disable that retry.
            self._session._retry_connection = False
        self._closed = False

    async def close(self) -> None:
        self._closed = True
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    async def _request(self, method: str, path: str, *, payload: object = None,
                       params: dict | None = None, response: str = "json", statuses: tuple[int, ...] = (200,)) -> object:
        if self._closed:
            raise BackendError("LuckPerms REST client is closed; call start explicitly to reopen", fault=Fault("unavailable", "initialize", "rest"))
        await self.start()
        session = self._session
        if session is None or session.closed:
            raise BackendError("LuckPerms REST client is closed", fault=Fault("unavailable", "initialize", "rest"))
        headers = {"Accept": "application/json"}
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            async with session.request(method, self._base_url + path, json=payload, params=params,
                                       headers=headers, allow_redirects=False) as res:
                if res.status not in statuses:
                    raise BackendHTTPError(res.status)
                chunks = bytearray()
                async for chunk in res.content.iter_chunked(65536):
                    chunks.extend(chunk)
                    if len(chunks) > _MAX_RESPONSE_BYTES:
                        raise BackendProtocolError("LuckPerms response exceeds size limit")
                if response == "ok":
                    if bytes(chunks).strip() != b"ok":
                        raise BackendProtocolError("Invalid LuckPerms acknowledgement")
                    return None
                if res.content_type != "application/json":
                    raise BackendProtocolError("Expected LuckPerms JSON content type")
                try:
                    return json.loads(chunks, object_pairs_hook=_json_object, parse_constant=_json_constant)
                except (ValueError, UnicodeError, RecursionError):
                    raise BackendProtocolError("Invalid LuckPerms JSON response") from None
        except BackendError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            raise BackendError("LuckPerms REST transport failed", fault=Fault("transport", "read", "rest")) from None

    async def health(self) -> dict:
        data = _object(await self._request("GET", "/health"))
        # The pinned HealthSerializer.Model uses 'healthy', unlike OpenAPI's
        # erroneous 'health' property. Preserve the actual official wire dict.
        if type(data.get("healthy")) is not bool or not isinstance(data.get("details"), dict):
            raise BackendProtocolError("Invalid LuckPerms health response")
        return data

    async def check(self, subject_id: str, permission: str, options: QueryOptions, *, kind: str = "user") -> PermissionDecision:
        path = _subject(kind, subject_id) + "/permission-check"
        _text(permission, "permission")
        if not isinstance(options, QueryOptions):
            raise ValueError("options must be QueryOptions")
        data = await self._request("POST", path, payload={"permission": permission, "queryOptions": options.to_payload()})
        return PermissionDecision.from_payload(data)

    async def get_user(self, uuid: str) -> dict:
        return _entity(await self._request("GET", _subject("user", uuid)), "user")

    async def create_user(self, uuid: str, username: str) -> dict:
        _text(username, "username")
        if len(username) > 16:
            raise ValueError("username must have at most 16 characters")
        payload = {"uniqueId": _uuid(uuid), "username": username}
        data = _object(await self._request("POST", "/user", payload=payload, statuses=(200, 201)))
        outcomes = data.get("outcomes")
        # PlayerSaveResultSerializer serializes the enum Set directly, unlike
        # Node/Promotion serializers which explicitly lowercase their strings.
        allowed = {"CLEAN_INSERT", "NO_CHANGE", "USERNAME_UPDATED", "OTHER_UNIQUE_IDS_PRESENT_FOR_USERNAME"}
        if not isinstance(outcomes, list) or any(not isinstance(o, str) or o not in allowed for o in outcomes):
            raise BackendProtocolError("Invalid LuckPerms player save response")
        return data

    async def delete_user(self, uuid: str) -> None:
        await self._request("DELETE", _subject("user", uuid), response="ok")

    async def list_users(self) -> list:
        return _names(await self._request("GET", "/user"), users=True)

    async def get_group(self, name: str) -> dict:
        return _entity(await self._request("GET", _subject("group", name)), "group")

    async def create_group(self, name: str) -> dict:
        return _entity(await self._request("POST", "/group", payload={"name": _name(name)}, statuses=(201,)), "group")

    async def delete_group(self, name: str) -> None:
        await self._request("DELETE", _subject("group", name), response="ok")

    async def list_groups(self) -> list:
        return _names(await self._request("GET", "/group"))

    async def get_nodes(self, kind: str, subject_id: str) -> list[PermissionNode]:
        return _nodes(await self._request("GET", _subject(kind, subject_id) + "/nodes"))

    async def get_meta(self, kind: str, subject_id: str) -> dict:
        """Effective metadata for one holder; resolved across inheritance."""
        return _metadata(await self._request("GET", _subject(kind, subject_id) + "/meta"))

    async def add_nodes(self, kind: str, subject_id: str, nodes: Iterable[PermissionNode], merge_strategy: str = "none") -> list[PermissionNode]:
        path = _subject(kind, subject_id) + "/nodes"
        payload = _node_payloads(nodes)
        if not isinstance(merge_strategy, str) or merge_strategy not in MERGE_STRATEGIES:
            raise ValueError("unsupported temporary node merge strategy")
        return _nodes(await self._request("PATCH", path, payload=payload, params={"temporaryNodeMergeStrategy": merge_strategy}))

    async def remove_nodes(self, kind: str, subject_id: str, nodes: Iterable[PermissionNode]) -> None:
        path = _subject(kind, subject_id) + "/nodes"
        payload = _node_payloads(nodes)
        if not payload:
            return
        await self._request("DELETE", path, payload=payload, response="ok")

    async def replace_nodes(self, kind: str, subject_id: str, nodes: Iterable[PermissionNode]) -> list[PermissionNode]:
        return _nodes(await self._request("PUT", _subject(kind, subject_id) + "/nodes", payload=_node_payloads(nodes)))

    async def clear_nodes(self, kind: str, subject_id: str) -> None:
        # ONLY this explicit operation sends an empty body (the official clear).
        await self._request("DELETE", _subject(kind, subject_id) + "/nodes", response="ok")

    async def list_tracks(self) -> list:
        return _names(await self._request("GET", "/track"))

    async def get_track(self, name: str) -> dict:
        return _track(await self._request("GET", "/track/" + quote(_name(name), safe="")))

    async def create_track(self, name: str) -> dict:
        return _track(await self._request("POST", "/track", payload={"name": _name(name)}, statuses=(201,)))

    async def update_track(self, name: str, groups: Iterable[str]) -> None:
        if isinstance(groups, (str, bytes, dict)):
            raise ValueError("groups must be a collection of names")
        payload = {"groups": [_name(group) for group in groups]}
        await self._request("PATCH", "/track/" + quote(_name(name), safe=""), payload=payload, response="ok")

    async def delete_track(self, name: str) -> None:
        await self._request("DELETE", "/track/" + quote(_name(name), safe=""), response="ok")

    async def _move(self, uuid: str, track: str, contexts: ContextSet, operation: str) -> dict:
        if not isinstance(contexts, ContextSet):
            raise ValueError("contexts must be ContextSet")
        data = _object(await self._request("POST", _subject("user", uuid) + "/" + operation,
                      payload={"track": _name(track), "context": contexts.to_pairs()}))
        statuses = {"success", "malformed_track", "ambiguous_call", "undefined_failure"}
        statuses |= {"added_to_first_group", "end_of_track"} if operation == "promote" else {"removed_from_first_group", "not_on_track"}
        if type(data.get("success")) is not bool or not isinstance(data.get("status"), str) or data["status"] not in statuses:
            raise BackendProtocolError("Invalid LuckPerms track operation response")
        return data

    async def promote(self, uuid: str, track: str, contexts: ContextSet) -> dict:
        return await self._move(uuid, track, contexts, "promote")

    async def demote(self, uuid: str, track: str, contexts: ContextSet) -> dict:
        return await self._move(uuid, track, contexts, "demote")

    async def lookup_user(self, *, username: str | None = None,
                          unique_id: str | None = None) -> dict | None:
        """Official username/uniqueId mapping; None when the server has no answer.

        The controller echoes the queried username back, so a hit only proves the
        mapping exists. ``?uniqueId=`` answers 404 for a user whose username is
        empty, which makes None a normal outcome rather than a failure.
        """
        if (username is None) == (unique_id is None):
            raise ValueError("lookup requires exactly one of username or unique_id")
        params = ({"username": _text(username, "username")} if username is not None
                  else {"uniqueId": _uuid(unique_id)})
        try:
            data = await self._request("GET", "/user/lookup", params=params)
        except BackendHTTPError as error:
            if error.status == 404:
                return None
            raise
        try:
            _object(data)
            _uuid(data["uniqueId"])
            _text(data["username"], "username")
        except (KeyError, TypeError, ValueError):
            raise BackendProtocolError("Invalid LuckPerms user lookup response") from None
        return data

    async def search_users(self, query: SearchQuery) -> list:
        """Official node search over stored user nodes; one request, no evaluation."""
        return _user_search_results(await self._request("GET", "/user/search", params=_search_params(query)))

    async def search_groups(self, query: SearchQuery) -> list:
        """Official node search over stored group nodes; the group half of a holder scan."""
        return _group_search_results(await self._request("GET", "/group/search", params=_search_params(query)))

    async def query_actions(self, query: ActionQuery) -> dict:
        """Official action log: {entries, overallSize}, filtered and paged by the query."""
        return _actions(await self._request("GET", "/action", params=_action_params(query)))

    async def push_update(self, subject_id: str | None = None) -> None:
        path = "/messaging/update"
        if subject_id is not None:
            path += "/" + _uuid(subject_id)
        await self._request("POST", path, response="ok", statuses=(202,))


def _operation_phase(function, phase):
    """Attach the logical phase across transport AND wire-model validation."""
    @wraps(function)
    async def run(*args, **kwargs):
        try:
            return await function(*args, **kwargs)
        except BackendError as error:
            if error.fault is not None and error.fault.phase == "read":
                error.fault = replace(error.fault, phase=phase)
            raise
    return run


# Explicit operation semantics: POST permission-check is not a write. No retries,
# context-global last result or shared mutable per-client operation state.
for _phase, _operations in {
    "health": ("health",), "permission_check": ("check",),
    "write": ("create_user", "delete_user", "create_group", "delete_group", "replace_nodes", "clear_nodes", "create_track", "update_track", "delete_track", "promote", "demote", "push_update"),
    "add": ("add_nodes",), "remove": ("remove_nodes",),
}.items():
    for _operation in _operations:
        setattr(LuckPermsClient, _operation, _operation_phase(getattr(LuckPermsClient, _operation), _phase))
del _phase, _operations, _operation
