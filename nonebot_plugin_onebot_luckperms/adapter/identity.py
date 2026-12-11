from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Protocol
from uuid import UUID, uuid5

from nonebot.adapters import Bot, Event

from ..backend.models import PermissionNode

# Public, stable identity namespace. Changing it changes every subject ID.
SUBJECT_NAMESPACE = UUID("786830e2-886e-5f2e-9df4-733b80d15043")

# The human behind a subject is recorded in two direct meta nodes. Read them from
# the subject's own node set only: GET /user/{id}'s metadata.meta is
# user.getCachedData().getMetaData(), i.e. resolved across inheritance, so a
# group-level meta node would alias onto every member of that group.
IDENTITY_META_PLATFORM = "platform"
IDENTITY_META_USER_ID = "userid"
IDENTITY_META_KEYS = (IDENTITY_META_PLATFORM, IDENTITY_META_USER_ID)


def _identity_value(value: object, label: str) -> str:
    # A dot would make the meta.<key>.<value> split rule-dependent inside
    # LuckPerms, so both halves are kept single-segment by construction.
    if (not isinstance(value, str) or not value or "." in value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError(f"{label} must be a nonempty string without dots or control characters")
    return value


def identity_nodes(user_id: str, platform: str = "onebot_v11") -> tuple[PermissionNode, ...]:
    """Direct meta nodes recording one external account behind a subject UUID."""
    canonical = _identity_value(canonical_platform(platform), "platform")
    if isinstance(user_id, str) and user_id.startswith("uuid:"):
        raise ValueError("identity requires an external user id, not a UUID reference")
    _identity_value(user_id, "user id")
    return (PermissionNode(f"meta.{IDENTITY_META_PLATFORM}.{canonical}", type="meta"),
            PermissionNode(f"meta.{IDENTITY_META_USER_ID}.{user_id}", type="meta"))


def read_identity(subject_id: str, nodes: Iterable[PermissionNode]) -> Optional[tuple[str, str]]:
    """Recover ``(platform, user_id)`` from one subject's direct nodes.

    The pair is trusted only when it hashes back to the same subject, so a stale,
    foreign or hand-edited meta node can never claim another person's identity.
    Conflicting duplicates are rejected rather than resolved by order.
    """
    try:
        expected = str(UUID(subject_id))
    except (ValueError, AttributeError, TypeError):
        return None
    found: Dict[str, str] = {}
    for node in nodes:
        if node.type != "meta":
            continue
        parts = node.key.split(".")
        if len(parts) != 3 or parts[0] != "meta" or parts[1] not in IDENTITY_META_KEYS:
            continue
        if found.setdefault(parts[1], parts[2]) != parts[2]:
            return None
    platform = found.get(IDENTITY_META_PLATFORM)
    user_id = found.get(IDENTITY_META_USER_ID)
    if not platform or not user_id:
        return None
    try:
        if subject_for_user(user_id, platform) != expected:
            return None
    except (ValueError, TypeError):
        return None
    return platform, user_id


@dataclass
class Identity:
    user_id: str
    platform: str
    group_id: Optional[str] = None
    role: str = "member"
    extra: Dict[str, Any] = field(default_factory=dict)


def canonical_platform(platform: str) -> str:
    if not isinstance(platform, str) or not platform.strip():
        raise ValueError("platform must be a nonempty string")
    platform = platform.strip().lower()
    # Compatibility alias: v11 private and group events share one subject.
    return "onebot_v11" if platform == "onebot_v11_private" else platform


def subject_for_user(user_id: str, platform: str = "onebot_v11") -> str:
    if not isinstance(user_id, str) or not user_id or user_id != user_id.strip():
        raise ValueError("user_id must be a nonempty string without surrounding whitespace")
    if user_id.startswith("uuid:"):
        return str(UUID(user_id[5:]))
    encoded = json.dumps([canonical_platform(platform), user_id], ensure_ascii=False, separators=(",", ":"))
    return str(uuid5(SUBJECT_NAMESPACE, encoded))


def subject_uuid(identity: Identity) -> str:
    # Event identities are always external IDs, never explicit command UUIDs.
    if identity.user_id.startswith("uuid:"):
        raise ValueError("event identity cannot be an explicit UUID reference")
    return subject_for_user(identity.user_id, identity.platform)


def subject_username(subject_id: str) -> str:
    return "ob" + UUID(subject_id).hex[:14]


class IdentityResolver(Protocol):
    async def resolve(self, bot: Bot, event: Event) -> Identity: ...


_resolver: Optional[IdentityResolver] = None


def set_resolver(resolver: Optional[IdentityResolver]) -> None:
    global _resolver
    _resolver = resolver


def get_resolver() -> Optional[IdentityResolver]:
    return _resolver


class OneBotV11Resolver:
    async def resolve(self, bot: Bot, event: Event) -> Identity:
        from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent

        if not isinstance(event, (GroupMessageEvent, PrivateMessageEvent)):
            raise ValueError("unsupported OneBot event")
        user_id = event.get_user_id()
        group_id = None
        role = "member"
        if isinstance(event, GroupMessageEvent):
            group_id = str(event.group_id)
            sender_role = getattr(event.sender, "role", None)
            if sender_role in {"owner", "admin", "member"}:
                role = sender_role
        return Identity(user_id=user_id, platform="onebot_v11", group_id=group_id, role=role)
