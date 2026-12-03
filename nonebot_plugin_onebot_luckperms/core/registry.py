from __future__ import annotations

from typing import Dict, List, Optional

from ..backend.models import ContextSet


class NodeRegistry:
    """Discovery/description metadata only; never an authorization source."""

    _nodes: Dict[str, dict] = {}

    @classmethod
    def register(cls, key: str, description: str = "", default: bool = False,
                 contexts: Optional[ContextSet] = None) -> None:
        if type(default) is not bool:
            raise ValueError("default must be a boolean")
        if default:
            raise ValueError("default=True is not supported; grant nodes in the official default group instead")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("node key must be a nonempty string")
        if contexts is not None and not isinstance(contexts, ContextSet):
            raise TypeError("contexts must be a ContextSet")
        if key not in cls._nodes:
            cls._nodes[key] = {"key": key, "description": description,
                               "default": False, "contexts": contexts if contexts is not None else ContextSet()}

    @classmethod
    def get(cls, key: str) -> Optional[dict]:
        info = cls._nodes.get(key)
        return dict(info) if info is not None else None

    @classmethod
    def list_all(cls) -> List[dict]:
        return [dict(info) for info in cls._nodes.values()]

    @classmethod
    def get_ancestors(cls, key: str) -> List[str]:
        parts = key.split(".")
        return [".".join(parts[:i]) for i in range(len(parts) - 1, 0, -1)]

    @classmethod
    def get_default(cls, key: str) -> bool:
        """Compatibility metadata accessor: no Python default grants exist."""
        return False


def register_node(key: str, description: str = "", default: bool = False,
                  contexts: Optional[ContextSet] = None) -> None:
    NodeRegistry.register(key, description, default, contexts)
