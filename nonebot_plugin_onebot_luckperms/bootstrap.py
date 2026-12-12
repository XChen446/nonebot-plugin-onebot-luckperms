"""Keep the reserved superusers group in step with the environment list.

The group carries one permission the plugin owns plus whatever other plugins have
granted to it. This module therefore never deletes the group and never removes a
node it did not declare: a delete-recreate cycle would silently drop those grants
on every restart.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable

from .faults import Fault, OperationResult
from .standalone.retry import fault_for, report_failure

from .adapter.identity import subject_for_user
from .backend import BackendHTTPError, LuckPermsClient, PermissionNode, SearchQuery

ENV_SUPERUSERS_GROUP = "_oblp_builtin_envsuperusers"
ENV_SUPERUSERS_PERMISSION = "luckperms.*"


def configured_subjects(superusers: Iterable[str]) -> tuple[str, ...]:
    """Use NoneBot's parsed set; only bare QQ IDs or OneBot-scoped QQ IDs."""
    subjects = set()
    for entry in superusers:
        if not isinstance(entry, str):
            raise ValueError("SUPERUSERS entries must be strings")
        if ":" in entry:
            adapter, user_id = entry.split(":", 1)
            if adapter != "onebot":
                # Other adapters' superusers do not refer to OneBot accounts.
                continue
        else:
            user_id = entry
        if not user_id or not user_id.isascii() or not user_id.isdecimal():
            raise ValueError("OneBot SUPERUSERS entries must contain a QQ number")
        subjects.add(subject_for_user(user_id))
    return tuple(sorted(subjects))


async def _sync_envsuperusers(client: LuckPermsClient, superusers: Iterable[str], progress) -> None:
    """Converge the reserved group in place; never destroy grants owned by others.

    Owned here: the group's own permission, and which users inherit it. Everything
    else in the group belongs to whoever put it there and is left untouched. Any
    failed or unknown write aborts startup. Multiple instances sharing this name
    must use the same SUPERUSERS list.
    """
    progress["phase"] = "validate"
    subjects = configured_subjects(superusers)  # Validate before any write.
    group = ENV_SUPERUSERS_GROUP
    inheritance = "group." + group
    # No other group may inherit the reserved name. The chat and editor layers
    # refuse that edit, so an existing reference is stale or forged, and it would
    # hand management rights to every member of that group the moment it resolves.
    progress["phase"] = "read"
    for name in await client.list_groups():
        if name.lower() == group:
            continue  # The reserved group itself is synchronized below, not cleaned.
        progress["phase"] = "read"
        nodes = await client.get_nodes("group", name)
        old = [node for node in nodes if node.type == "inheritance" and node.key.lower() == inheritance]
        if old:
            progress["phase"] = "remove"
            progress["write"] = True
            await client.remove_nodes("group", name, old)
            progress["steps"].append("remove")
            progress["phase"] = "verify"
            stored = await client.get_nodes("group", name)
            if any(node.type == "inheritance" and node.key.lower() == inheritance for node in stored):
                raise RuntimeError("Reserved group still has group references; aborting bootstrap")
    progress["phase"] = "read"
    try:
        await client.get_group(group)
    except BackendHTTPError as exc:
        if exc.status != 404:
            raise
        progress["phase"] = "add"
        progress["write"] = True
        await client.create_group(group)
        progress["steps"].append("add")
    # Only the plugin's own permission is asserted; sibling nodes are not read as
    # a whitelist, because other plugins may keep their own grants here.
    expected = PermissionNode(ENV_SUPERUSERS_PERMISSION)
    progress["phase"] = "read"
    stored = await client.get_nodes("group", group)
    if not any(node.to_payload() == expected.to_payload() for node in stored):
        progress["phase"] = "add"
        progress["write"] = True
        await client.add_nodes("group", group, [expected])
        progress["steps"].append("add")
        progress["phase"] = "verify"
        stored = await client.get_nodes("group", group)
        if not any(node.to_payload() == expected.to_payload() for node in stored):
            raise RuntimeError("Reserved group permission was not applied; aborting bootstrap")
    # Membership converges in both directions: joiners are added, leavers removed.
    progress["phase"] = "read"
    current = {match["uniqueId"] for match in await client.search_users(SearchQuery(group=group))}
    for subject in sorted(current - set(subjects)):
        progress["phase"] = "read"
        nodes = await client.get_nodes("user", subject)
        old = [node for node in nodes if node.type == "inheritance" and node.key.lower() == inheritance]
        if old:
            progress["phase"] = "remove"
            progress["write"] = True
            await client.remove_nodes("user", subject, old)
            progress["steps"].append("remove")
    for subject in sorted(set(subjects) - current):
        # Node endpoints load/save the official User; do not overwrite usernames
        # with POST /user merely to initialize permission storage.
        progress["phase"] = "add"
        progress["write"] = True
        await client.add_nodes("user", subject, [PermissionNode(inheritance)])
        progress["steps"].append("add")
    progress["phase"] = "verify"
    final = {match["uniqueId"] for match in await client.search_users(SearchQuery(group=group))}
    if final != set(subjects):
        raise RuntimeError("Reserved group membership differs from SUPERUSERS")


async def sync_envsuperusers(client: LuckPermsClient, superusers: Iterable[str]) -> None:
    progress = {"phase": "validate", "write": False, "steps": []}
    try:
        await _sync_envsuperusers(client, superusers, progress)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        fault = fault_for(error, progress["phase"], "bootstrap")
        if isinstance(error, ValueError) and not progress["write"]:
            fault = Fault("configuration", "validate", "bootstrap")
        result = OperationResult("unknown" if progress["write"] else "not_started", progress["write"], tuple(progress["steps"]), fault)
        error.fault = fault
        error.operation_result = result
        report_failure(error, progress["phase"], "bootstrap", "startup")
        raise
