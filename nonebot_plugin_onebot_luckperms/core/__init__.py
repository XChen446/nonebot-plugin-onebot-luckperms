"""Platform metadata and contexts, not a permission engine."""
from .models import ContextSet, PermissionNode, QueryOptions
from .registry import NodeRegistry, register_node
from .context_provider import register_context_provider, ContextProvider

__all__ = [
    "ContextSet", "PermissionNode", "QueryOptions", "NodeRegistry",
    "register_node", "register_context_provider", "ContextProvider",
]
