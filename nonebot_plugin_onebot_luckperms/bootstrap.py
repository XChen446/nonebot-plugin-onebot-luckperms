"""Rebuild the exclusively plugin-owned environment superusers group."""
from __future__ import annotations

from collections.abc import Iterable

from .adapter.identity import subject_for_user
from .backend import BackendHTTPError, LuckPermsClient, PermissionNode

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


async def rebuild_envsuperusers(client: LuckPermsClient, superusers: Iterable[str]) -> None:
    """Destructive reserved-group rebuild, including dangling user/group references.

    No local grants, source tags or ledger. Any failed/unknown write aborts
    startup. Multiple instances sharing this name must use the same list.
    """
    subjects = configured_subjects(superusers)  # Validate before destructive work.
    group = ENV_SUPERUSERS_GROUP
    inheritance = "group." + group
    # Deleting a group does not reliably delete users' inheritance nodes.
    # Query by group even if the group itself is missing after an interrupted run.
    for match in await client.search_users(group=group):
        subject = match["uniqueId"]
        nodes = await client.get_nodes("user", subject)
        old = [node for node in nodes if node.type == "inheritance" and node.key.lower() == inheritance]
        await client.remove_nodes("user", subject, old)
    if await client.search_users(group=group):
        raise RuntimeError("Reserved group still has user references; aborting bootstrap")
    # Other groups can retain the same dangling inheritance and grant every
    # member management rights when the reserved name is recreated. Enumerate
    # direct official nodes, without calculating inheritance locally.
    for name in await client.list_groups():
        if name.lower() == group:
            continue  # The reserved group itself is deleted below.
        nodes = await client.get_nodes("group", name)
        old = [node for node in nodes if node.type == "inheritance" and node.key.lower() == inheritance]
        if old:
            await client.remove_nodes("group", name, old)
            stored = await client.get_nodes("group", name)
            if any(node.type == "inheritance" and node.key.lower() == inheritance for node in stored):
                raise RuntimeError("Reserved group still has group references; aborting bootstrap")
    try:
        await client.delete_group(group)
    except BackendHTTPError as exc:
        if exc.status != 404:
            raise
    await client.create_group(group)
    expected = PermissionNode(ENV_SUPERUSERS_PERMISSION)
    await client.add_nodes("group", group, [expected])
    stored = await client.get_nodes("group", group)
    if len(stored) != 1 or stored[0].to_payload() != expected.to_payload():
        raise RuntimeError("Reserved group permissions do not match bootstrap configuration")
    for subject in subjects:
        # Node endpoints load/save the official User; do not overwrite usernames
        # with POST /user merely to initialize permission storage.
        node = PermissionNode(inheritance)
        await client.add_nodes("user", subject, [node])
        stored = await client.get_nodes("user", subject)
        if not any(n.type == "inheritance" and n.to_payload() == node.to_payload() for n in stored):
            raise RuntimeError("Reserved group membership was not confirmed")
    final = {match["uniqueId"] for match in await client.search_users(group=group)}
    if final != set(subjects):
        raise RuntimeError("Reserved group membership differs from SUPERUSERS")
