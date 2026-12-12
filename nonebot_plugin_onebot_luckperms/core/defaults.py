"""Carry declared default grants into the official ``default`` group.

``register_node(..., default=True)`` states an intent. This module is the only
place that carries it out, and it does so through LuckPerms rather than through a
local decision, so a single authority stays in charge of every grant.

Only nodes this process declared are ever written. Anything else already in the
default group is left alone: official nodes carry no owner field, so a hand-added
node is indistinguishable from a stale declaration, and removing it would quietly
revoke an operator's grant. A declaration dropped from the code is therefore
cleaned up in LuckPerms, where every other grant is maintained.
"""
from __future__ import annotations

from typing import Tuple

from nonebot.log import logger

from .registry import NodeRegistry
from ..backend.client import LuckPermsClient
from ..backend.models import PermissionNode

DEFAULT_GROUP = "default"


async def sync_default_nodes(client: LuckPermsClient) -> Tuple[str, ...]:
    """Ensure every declared default node is granted in the default group.

    Returns the declared keys, sorted. Declaring nothing reads and writes nothing,
    so a deployment that never uses ``default=True`` keeps the previous startup
    behaviour exactly.
    """
    declared = NodeRegistry.declared_defaults()
    if not declared:
        return ()
    desired = {info["key"]: PermissionNode(info["key"], contexts=info["contexts"]) for info in declared}
    stored = await client.get_nodes("group", DEFAULT_GROUP)
    present = {node.key for node in stored}
    missing = [desired[key] for key in sorted(desired) if key not in present]
    if missing:
        await client.add_nodes("group", DEFAULT_GROUP, missing)
        # Re-read so a partially applied write cannot pass as success.
        stored = await client.get_nodes("group", DEFAULT_GROUP)
        present = {node.key for node in stored}
    unapplied = sorted(set(desired) - present)
    if unapplied:
        raise RuntimeError(
            "Declared default nodes are missing from the official default group: " + ", ".join(unapplied))
    enabled = {node.key for node in stored if node.value is True}
    disabled = sorted(key for key in desired if key in present and key not in enabled)
    if disabled:
        # An operator stored this key with value=false. Overwriting it would turn
        # their explicit denial back into a grant, so report it instead.
        logger.warning(
            "OBLP declared default nodes are stored disabled and were left as configured: {}",
            ", ".join(disabled))
    return tuple(sorted(desired))
