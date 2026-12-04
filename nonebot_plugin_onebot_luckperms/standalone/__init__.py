"""Owned, explicitly started local LuckPerms runtime (no import-time I/O)."""
from .runtime import ManagedStandalone, ManagedStandaloneError

__all__ = ["ManagedStandalone", "ManagedStandaloneError"]
