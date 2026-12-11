"""Rebuild the exclusively plugin-owned environment superusers group."""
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


async def _rebuild_envsuperusers(client: LuckPermsClient, superusers: Iterable[str], progress) -> None:
    """Destructive reserved-group rebuild, including dangling user/group references.

    No local grants, source tags or ledger. Any failed/unknown write aborts
    startup. Multiple instances sharing this name must use the same list.
    """
    progress["phase"] = "validate"
    subjects = configured_subjects(superusers)  # Validate before destructive work.
    group = ENV_SUPERUSERS_GROUP
    inheritance = "group." + group
    # Deleting a group does not reliably delete users' inheritance nodes.
    # Query by group even if the group itself is missing after an interrupted run.
    progress["phase"] = "read"
    for match in await client.search_users(SearchQuery(group=group)):
        subject = match["uniqueId"]
        progress["phase"] = "read"
        nodes = await client.get_nodes("user", subject)
        old = [node for node in nodes if node.type == "inheritance" and node.key.lower() == inheritance]
        progress["phase"] = "remove"
        progress["write"] = True
        await client.remove_nodes("user", subject, old)
        progress["steps"].append("remove")
    progress["phase"] = "verify"
    if await client.search_users(SearchQuery(group=group)):
        raise RuntimeError("Reserved group still has user references; aborting bootstrap")
    # Other groups can retain the same dangling inheritance and grant every
    # member management rights when the reserved name is recreated. Enumerate
    # direct official nodes, without calculating inheritance locally.
    progress["phase"] = "read"
    for name in await client.list_groups():
        if name.lower() == group:
            continue  # The reserved group itself is deleted below.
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
    try:
        progress["phase"] = "remove"
        progress["write"] = True
        await client.delete_group(group)
        progress["steps"].append("remove")
    except BackendHTTPError as exc:
        if exc.status != 404:
            raise
    progress["phase"] = "add"
    progress["write"] = True
    await client.create_group(group)
    progress["steps"].append("add")
    expected = PermissionNode(ENV_SUPERUSERS_PERMISSION)
    progress["phase"] = "add"
    progress["write"] = True
    await client.add_nodes("group", group, [expected])
    progress["steps"].append("add")
    progress["phase"] = "verify"
    stored = await client.get_nodes("group", group)
    if len(stored) != 1 or stored[0].to_payload() != expected.to_payload():
        raise RuntimeError("Reserved group permissions do not match bootstrap configuration")
    for subject in subjects:
        # Node endpoints load/save the official User; do not overwrite usernames
        # with POST /user merely to initialize permission storage.
        node = PermissionNode(inheritance)
        progress["phase"] = "add"
        progress["write"] = True
        await client.add_nodes("user", subject, [node])
        progress["steps"].append("add")
        progress["phase"] = "verify"
        stored = await client.get_nodes("user", subject)
        if not any(n.type == "inheritance" and n.to_payload() == node.to_payload() for n in stored):
            raise RuntimeError("Reserved group membership was not confirmed")
    progress["phase"] = "verify"
    final = {match["uniqueId"] for match in await client.search_users(SearchQuery(group=group))}
    if final != set(subjects):
        raise RuntimeError("Reserved group membership differs from SUPERUSERS")


async def rebuild_envsuperusers(client: LuckPermsClient, superusers: Iterable[str]) -> None:
    progress = {"phase": "validate", "write": False, "steps": []}
    try:
        await _rebuild_envsuperusers(client, superusers, progress)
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
