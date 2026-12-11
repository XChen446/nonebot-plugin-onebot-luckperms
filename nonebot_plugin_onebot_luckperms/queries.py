"""Consumer-facing read queries over the official backend.

Every function here reads stored official state or asks the official server to
evaluate it. None of them evaluates permissions, inheritance, wildcards or
contexts locally, and none of them caches: each call is answered by the official
server at the moment it is made.

They raise :class:`BackendError` (carrying a ``fault``) rather than returning a
fault-bearing result, so a caller that forgets to look ends up with an exception
instead of a silently empty answer.
"""
from __future__ import annotations

from .adapter.identity import read_identity
from .backend.models import ActionQuery, BackendError, PermissionDecision, QueryOptions, SearchQuery
from .backend.runtime import get_backend
from .core.holders import HolderReport, find_node_holders
from .faults import Fault

# Safety bounds for candidate enumeration. A hostile or accidental graph must not
# turn one call into an unbounded number of official requests.
MAX_GROUPS = 256
MAX_SUBJECTS = 512
WILDCARD = "*"


class EnumerationLimitError(RuntimeError):
    """Candidate enumeration hit a safety bound instead of returning a partial set."""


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


def _candidate_keys(node_key: str) -> tuple[str, ...]:
    """Every stored key that can satisfy ``node_key``: exact, dotted wildcards, ``*``.

    LuckPerms matches dotted wildcards by segment prefix, so the set is bounded:
    for ``a.b.c`` it is ``a.b.c``, ``a.b.*``, ``a.*`` and ``*``. Regex nodes are
    not enumerated; deciding those would mean evaluating them here.
    """
    if not isinstance(node_key, str) or not node_key or any(ord(c) < 32 or ord(c) == 127 for c in node_key):
        raise ValueError("node key must be a nonempty string without control characters")
    parts = node_key.split(".")
    keys = [node_key]
    for index in range(len(parts) - 1, 0, -1):
        keys.append(".".join(parts[:index]) + ".*")
    keys.append(WILDCARD)
    return tuple(dict.fromkeys(keys))


async def effective_subjects(node_key: str, options: QueryOptions, *,
                             max_groups: int = MAX_GROUPS,
                             max_subjects: int = MAX_SUBJECTS) -> dict[str, str | None]:
    """Subjects the official server answers ``true`` for, with the key that matched.

    Candidates come from stored nodes only: the exact key, every dotted wildcard
    that can cover it, ``*``, and the transitive group descendants of every group
    holding any of those keys. Each candidate is then checked by the official
    server with ``options``, so the work is bounded by who holds something
    relevant rather than by how many subjects exist.

    ``matched_key`` is whatever the server reports as the matching node, and None
    when it answers true without one. It is never replaced by the requested key:
    a subject covered only by ``a.b.*`` must stay distinguishable from one holding
    ``a.b.c`` explicitly.

    Regex permission nodes are outside the candidate scan, so a subject whose only
    grant is one is missed. The answer is relative to ``options``: another context
    set can answer differently.
    """
    if not isinstance(options, QueryOptions):
        raise ValueError("options must be QueryOptions")
    client = _client()
    subjects: set[str] = set()
    groups: set[str] = set()
    for key in _candidate_keys(node_key):
        for item in await client.search_users(SearchQuery(key=key)):
            subjects.add(item["uniqueId"])
        for item in await client.search_groups(SearchQuery(key=key)):
            groups.add(item["name"])
    # Walk down the inheritance graph. search_groups(group=G) returns the groups
    # that directly inherit G, so this reaches every subject whose chain includes
    # a group holding one of the candidate keys. A visited set makes cycles safe.
    pending = list(groups)
    while pending:
        name = pending.pop()
        for item in await client.search_groups(SearchQuery(group=name)):
            child = item["name"]
            if child in groups:
                continue
            groups.add(child)
            if len(groups) > max_groups:
                raise EnumerationLimitError(
                    f"effective_subjects exceeded {max_groups} groups; narrow the key")
            pending.append(child)
    for name in groups:
        for item in await client.search_users(SearchQuery(group=name)):
            subjects.add(item["uniqueId"])
    if len(subjects) > max_subjects:
        raise EnumerationLimitError(
            f"effective_subjects exceeded {max_subjects} subjects; narrow the key")
    matched: dict[str, str | None] = {}
    for subject in sorted(subjects):
        decision = await client.check(subject, node_key, options)
        if decision.allowed:
            matched[subject] = decision.node.key if decision.node is not None else None
    return matched


async def check_subject(subject_id: str, node_key: str, options: QueryOptions) -> PermissionDecision:
    """One official check for a subject that is not the current event's sender.

    The caller decides what the extra detail is for: ``node`` carries the matched
    key with its contexts and expiry, including for a negated node that answered
    ``false`` - which is how an explicit opt-out stays distinguishable from never
    having held the permission at all.
    """
    if not isinstance(options, QueryOptions):
        raise ValueError("options must be QueryOptions")
    return await _client().check(subject_id, node_key, options)
