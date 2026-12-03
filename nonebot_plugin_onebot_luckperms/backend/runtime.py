"""Explicit process lifecycle reference, not a permission-result cache."""
from __future__ import annotations
from .client import LuckPermsClient

_backend: LuckPermsClient | None = None


def get_backend() -> LuckPermsClient | None:
    return _backend


def set_backend(client: LuckPermsClient | None) -> None:
    global _backend
    if client is not None and not isinstance(client, LuckPermsClient):
        raise TypeError("backend must be LuckPermsClient or None")
    _backend = client
