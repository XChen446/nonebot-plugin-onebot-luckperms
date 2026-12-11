"""Consumer-facing read queries over the official backend.

Every function here reads stored official state. None of them evaluates
permissions, inheritance or contexts, and none of them caches: each call is
answered by the official server at the moment it is made.

They raise :class:`BackendError` (carrying a ``fault``) rather than returning a
fault-bearing result, so a caller that forgets to look ends up with an exception
instead of a silently empty answer.
"""
from __future__ import annotations

from .adapter.identity import read_identity
from .backend.models import ActionQuery, BackendError, SearchQuery
from .backend.runtime import get_backend
from .core.holders import HolderReport, find_node_holders
from .faults import Fault


def _client():
    client = get_backend()
    if client is None:
        raise BackendError("The official backend is not initialized; query after startup",
                           fault=Fault("not_initialized", "initialize", "rest"))
    return client


async def search_users(query: SearchQuery) -> list:
    """Official stored-node search over users: ``[{uniqueId, results}]``."""
    return await _client().search_users(query)


async def search_groups(query: SearchQuery) -> list:
    """Official stored-node search over groups: ``[{name, results}]``."""
    return await _client().search_groups(query)


async def find_holders(node_key: str) -> HolderReport:
    """Who stores this key: direct users, direct groups, and their direct members.

    A stored-node scan, not an effective audience. Multi-level inheritance and
    wildcards are invisible here, so a subject can pass ``require()`` for this
    key and still never appear in the report.
    """
    return await find_node_holders(_client(), node_key)


async def lookup_user(*, username: str | None = None, unique_id: str | None = None) -> dict | None:
    """Official ``{uniqueId, username}`` mapping, or None when there is none."""
    return await _client().lookup_user(username=username, unique_id=unique_id)


async def read_subject_identity(subject_id: str) -> tuple[str, str] | None:
    """``(platform, user_id)`` recorded for one subject, or None.

    Reads the subject's own direct nodes only. Never use ``GET /user/{id}``'s
    ``metadata``: that field is inheritance-resolved, so a group-level meta node
    would be reported as every member's identity.
    """
    return read_identity(subject_id, await _client().get_nodes("user", subject_id))


async def read_effective_meta(subject_id: str, *, kind: str = "user") -> dict:
    """Resolved ``prefix`` / ``suffix`` / ``primaryGroup`` / ``meta`` for one holder.

    The mirror image of :func:`read_subject_identity`: this is deliberately
    inheritance-resolved (official CachedMetaData), so it must never be used to
    decide who somebody is.
    """
    return await _client().get_meta(kind, subject_id)


async def read_actions(query: ActionQuery) -> dict:
    """One page of the official action log: ``{entries, overallSize}``."""
    return await _client().query_actions(query)
