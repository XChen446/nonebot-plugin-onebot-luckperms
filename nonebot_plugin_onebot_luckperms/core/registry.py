from __future__ import annotations

from typing import Dict, List, Optional

from ..backend.models import ContextSet


class NodeRegistry:
    """Discovery/description metadata plus the default grants a plugin declares.

    ``register_node(..., default=True)`` still authorizes nothing on its own:
    :func:`..core.defaults.sync_default_nodes` mirrors every declared default into
    the official ``default`` group at startup, so LuckPerms stays the single
    authority. Nothing here is consulted while a permission check runs.
    """

    _nodes: Dict[str, dict] = {}

    @classmethod
    def register(cls, key: str, description: str = "", default: bool = False,
                 contexts: Optional[ContextSet] = None) -> None:
        if type(default) is not bool:
            raise ValueError("default must be a boolean")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("node key must be a nonempty string")
        if contexts is not None and not isinstance(contexts, ContextSet):
            raise TypeError("contexts must be a ContextSet")
        existing = cls._nodes.get(key)
        if existing is None:
            cls._nodes[key] = {"key": key, "description": description,
                               "default": default, "contexts": contexts if contexts is not None else ContextSet()}
            return
        # The first declaration keeps the description, but a conflicting default
        # is a configuration error: silently keeping either value would leave one
        # caller's declared grant unapplied without saying so.
        if existing["default"] is not default:
            raise ValueError(
                f"node {key!r} is already registered with default={existing['default']}; "
                "a node's default grant must be declared consistently")

    @classmethod
    def get(cls, key: str) -> Optional[dict]:
        info = cls._nodes.get(key)
        return dict(info) if info is not None else None

    @classmethod
    def list_all(cls) -> List[dict]:
        return [dict(info) for info in cls._nodes.values()]

    @classmethod
    def declared_defaults(cls) -> List[dict]:
        """Metadata for every node declared with ``default=True``."""
        return [dict(info) for info in cls._nodes.values() if info["default"]]

    @classmethod
    def get_ancestors(cls, key: str) -> List[str]:
        parts = key.split(".")
        return [".".join(parts[:i]) for i in range(len(parts) - 1, 0, -1)]

    @classmethod
    def get_default(cls, key: str) -> bool:
        """Whether the node declares a grant in the official default group."""
        info = cls._nodes.get(key)
        return bool(info["default"]) if info is not None else False


def register_node(key: str, description: str = "", default: bool = False,
                  contexts: Optional[ContextSet] = None) -> None:
    NodeRegistry.register(key, description, default, contexts)
