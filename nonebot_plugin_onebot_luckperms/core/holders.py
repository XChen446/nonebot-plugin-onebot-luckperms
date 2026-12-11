"""Stored-node holder scan; never a permission or inheritance evaluation.

Both halves come from the official search endpoints, which match a holder's own
stored nodes. Multi-level group inheritance and wildcard keys (``a.*``, ``*``)
are therefore invisible here: a subject can pass ``check`` for a key that this
scan never returns, and a group-of-a-group member never appears under the inner
group. Callers must present the result as a direct-holder report, not as an
effective audience.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from ..backend.models import PermissionNode, SearchQuery


def _text(value: object, label: str) -> str:
    if (not isinstance(value, str) or not value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError(f"{label} must be a nonempty string without control characters")
    return value


def _nodes(payloads: object) -> tuple[PermissionNode, ...]:
    return tuple(PermissionNode.from_payload(node) for node in payloads)


@dataclass(frozen=True)
class HolderReport:
    """Direct holders of one node key, split by where the node is stored."""

    node_key: str
    users: Mapping[str, tuple[PermissionNode, ...]] = field(default_factory=dict)
    groups: Mapping[str, tuple[PermissionNode, ...]] = field(default_factory=dict)
    members: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _text(self.node_key, "node key")
        for name in ("users", "groups", "members"):
            value = getattr(self, name)
            if not isinstance(value, Mapping):
                raise ValueError(f"{name} must be a mapping")
            object.__setattr__(self, name, MappingProxyType(
                {key: tuple(item) for key, item in value.items()}))

    @property
    def subjects(self) -> tuple[str, ...]:
        """Direct holders plus the direct members of every matching group."""
        found = set(self.users)
        for member in self.members.values():
            found.update(member)
        return tuple(sorted(found))

    @property
    def requests(self) -> int:
        """Official requests this report cost: two searches plus one per group."""
        return 2 + len(self.groups)


async def find_node_holders(client, node_key: str) -> HolderReport:
    """Scan stored nodes for one key: direct users, direct groups, group members.

    Cost is ``2 + len(groups)`` official requests, independent of how many
    subjects hold the node. Nothing is cached and nothing is evaluated locally.
    """
    _text(node_key, "node key")
    users = await client.search_users(SearchQuery(key=node_key))
    groups = await client.search_groups(SearchQuery(key=node_key))
    holders = {item["uniqueId"]: _nodes(item["results"]) for item in users}
    group_nodes = {item["name"]: _nodes(item["results"]) for item in groups}
    members = {}
    for group in group_nodes:
        found = await client.search_users(SearchQuery(group=group))
        members[group] = tuple(sorted(item["uniqueId"] for item in found))
    return HolderReport(node_key, holders, group_nodes, members)
