from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Protocol
from uuid import UUID, uuid5

from nonebot.adapters import Bot, Event

# Public, stable identity namespace. Changing it changes every subject ID.
SUBJECT_NAMESPACE = UUID("786830e2-886e-5f2e-9df4-733b80d15043")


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
