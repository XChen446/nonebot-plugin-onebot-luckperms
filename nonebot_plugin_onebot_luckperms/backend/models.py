"""Strict wire models for the official LuckPerms REST API (no evaluation)."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal


from ..faults import Fault


class BackendError(Exception):
    """A backend operation failed; the optional fault contains controlled data only."""
    def __init__(self, *args, fault: Fault | None = None):
        self.fault = fault
        super().__init__(*args)


class BackendHTTPError(BackendError):
    def __init__(self, status: int, *, fault: Fault | None = None):
        self.status = status
        super().__init__(f"LuckPerms REST request failed (HTTP {status})", fault=fault or
                         Fault("backend_auth" if status in (401, 403) else "http", "read", "rest", status=status))


class BackendProtocolError(BackendError):
    """An official response did not match its wire contract."""
    def __init__(self, *args, fault: Fault | None = None):
        super().__init__(*args, fault=fault or Fault("protocol", "read", "rest"))


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"{label} must be a nonempty string without control characters")
    return value


@dataclass(frozen=True)
class ContextSet:
    """Immutable set of pairs; equal keys with distinct values are retained."""
    _pairs: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self._pairs, (str, bytes, Mapping)):
            raise ValueError("contexts must be pairs")
        pairs = []
        for pair in self._pairs:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise ValueError("contexts must be pairs")
            pairs.append((_text(pair[0], "context key"), _text(pair[1], "context value")))
        object.__setattr__(self, "_pairs", tuple(sorted(set(pairs))))

    @classmethod
    def from_dict(cls, contexts: Mapping[str, str]) -> ContextSet:
        if not isinstance(contexts, Mapping):
            raise ValueError("contexts must be a mapping")
        return cls(tuple(contexts.items()))

    @classmethod
    def from_pairs(cls, pairs: Iterable[Mapping[str, str]]) -> ContextSet:
        if isinstance(pairs, (str, bytes, Mapping)):
            raise ValueError("contexts must be an array of key/value objects")
        result = []
        for pair in pairs:
            if not isinstance(pair, Mapping) or set(pair) != {"key", "value"}:
                raise ValueError("context pair must contain exactly key and value")
            result.append((_text(pair["key"], "context key"), _text(pair["value"], "context value")))
        return cls(tuple(result))

    def with_context(self, key: str, value: str) -> ContextSet:
        return ContextSet(self._pairs + ((_text(key, "context key"), _text(value, "context value")),))

    def to_pairs(self) -> list[dict[str, str]]:
        return [{"key": k, "value": v} for k, v in self._pairs]

    def to_dict(self) -> dict[str, str]:
        result = dict(self._pairs)
        if len(result) != len(self._pairs):
            raise ValueError("multi-valued contexts cannot be represented as a dict")
        return result

    def is_empty(self) -> bool:
        return not self._pairs


DEFAULT_QUERY_FLAGS = (
    "resolve_inheritance",
    "include_nodes_without_server_context",
    "include_nodes_without_world_context",
    "apply_inheritance_nodes_without_server_context",
    "apply_inheritance_nodes_without_world_context",
)
NODE_TYPES = frozenset(("permission", "regex_permission", "inheritance", "prefix", "suffix", "meta", "weight", "display_name"))
# SearchRequest.parse maps the `type` query parameter onto NodeType, but has no
# case for plain PERMISSION; that key is simply unreachable through search.
SEARCH_NODE_TYPES = frozenset(NODE_TYPES - {"permission"})


@dataclass(frozen=True)
class QueryOptions:
    mode: str = "contextual"
    contexts: ContextSet = field(default_factory=ContextSet)
    flags: tuple[str, ...] = DEFAULT_QUERY_FLAGS

    def __post_init__(self) -> None:
        if self.mode not in ("contextual", "non_contextual"):
            raise ValueError("unsupported query mode")
        if not isinstance(self.contexts, ContextSet):
            raise ValueError("contexts must be ContextSet")
        if isinstance(self.flags, (str, bytes, Mapping)):
            raise ValueError("flags must be a collection of official flags")
        flags = tuple(self.flags)
        # Pinned REST deserializes a plain Set, then the official builder calls
        # EnumSet.copyOf(Set), which cannot infer the enum type for an empty Set.
        # Reject this wire limitation explicitly instead of sending a known 400.
        if not flags:
            raise ValueError("empty query flags are unsupported by the pinned REST backend")
        if any(not isinstance(f, str) or f not in DEFAULT_QUERY_FLAGS for f in flags):
            raise ValueError("unsupported query flag")
        if len(set(flags)) != len(flags):
            raise ValueError("duplicate query flag")
        object.__setattr__(self, "flags", flags)

    def to_payload(self) -> dict:
        return {"mode": self.mode, "contexts": self.contexts.to_pairs(), "flags": list(self.flags)}


@dataclass(frozen=True)
class SearchQuery:
    """One official node matcher for GET /user/search and GET /group/search.

    The official ``SearchRequest.parse`` returns the first non-empty parameter in
    the order key, keyStartsWith, metaKey, type, group and ignores the rest, so a
    second selector is never evaluated. Accepting several here would let an
    unread filter look applied; accepting exactly one keeps the caller honest.
    The selectors match *stored* nodes only, never resolved inheritance.
    """

    key: str | None = None
    key_starts_with: str | None = None
    meta_key: str | None = None
    node_type: str | None = None
    group: str | None = None

    def __post_init__(self) -> None:
        selectors = {"key": self.key, "keyStartsWith": self.key_starts_with,
                     "metaKey": self.meta_key, "type": self.node_type, "group": self.group}
        given = {name: value for name, value in selectors.items() if value is not None}
        if len(given) != 1:
            raise ValueError("search requires exactly one selector")
        name, value = next(iter(given.items()))
        _text(value, f"search {name}")
        if name == "type" and value not in SEARCH_NODE_TYPES:
            raise ValueError("unsupported search node type")

    def to_params(self) -> dict[str, str]:
        for name, value in (("key", self.key), ("keyStartsWith", self.key_starts_with),
                            ("metaKey", self.meta_key), ("type", self.node_type), ("group", self.group)):
            if value is not None:
                return {name: value}
        raise ValueError("search requires exactly one selector")


@dataclass(frozen=True)
class PermissionNode:
    key: str
    value: bool = True
    expiry: int | None = None
    contexts: ContextSet = field(default_factory=ContextSet)
    type: str | None = None

    def __post_init__(self) -> None:
        _text(self.key, "node key")
        if type(self.value) is not bool:
            raise ValueError("node value must be boolean")
        if self.expiry is not None and (type(self.expiry) is not int or self.expiry <= 0 or self.expiry > 9223372036854775807):
            raise ValueError("node expiry must be a positive signed 64-bit integer")
        if not isinstance(self.contexts, ContextSet):
            raise ValueError("node contexts must be ContextSet")
        if self.type is not None and (not isinstance(self.type, str) or self.type not in NODE_TYPES):
            raise ValueError("unsupported node type")

    def to_payload(self) -> dict:
        payload = {"key": self.key, "value": self.value, "context": self.contexts.to_pairs()}
        if self.expiry is not None:
            payload["expiry"] = self.expiry
        return payload

    @classmethod
    def from_payload(cls, payload: object) -> PermissionNode:
        try:
            if not isinstance(payload, dict) or not {"key", "type", "value", "context"}.issubset(payload):
                raise ValueError("missing node fields")
            if payload["type"] is None or not isinstance(payload["context"], list):
                raise ValueError("invalid node fields")
            return cls(key=payload["key"], value=payload["value"], expiry=payload.get("expiry"),
                       contexts=ContextSet.from_pairs(payload["context"]), type=payload["type"])
        except (TypeError, ValueError):
            raise BackendProtocolError("Invalid LuckPerms node response") from None


@dataclass(frozen=True)
class PermissionDecision:
    result: Literal["true", "false", "undefined"]
    node: PermissionNode | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.result, str) or self.result not in ("true", "false", "undefined"):
            raise BackendProtocolError("Invalid LuckPerms permission result")
        if self.node is not None and not isinstance(self.node, PermissionNode):
            raise BackendProtocolError("Invalid LuckPerms permission node")

    @property
    def allowed(self) -> bool:
        return self.result == "true"

    @classmethod
    def from_payload(cls, payload: object) -> PermissionDecision:
        if not isinstance(payload, dict) or "result" not in payload:
            raise BackendProtocolError("Invalid LuckPerms permission response")
        raw_node = payload.get("node")
        return cls(payload["result"], None if raw_node is None else PermissionNode.from_payload(raw_node))
