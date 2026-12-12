# nonebot-plugin-onebot-luckperms (OBLP)

A LuckPerms permission library for NoneBot2 + OneBot v11 bots.

**Manage permissions in your QQ group exactly the way you manage them on a MC server.** Permission groups, inheritance, contexts, temporary nodes, tracks, command syntax — the same LuckPerms semantics throughout. If you already know LuckPerms, there is nothing new to learn.

Only the contexts change, not the model: here `group_id` is a QQ group number, `role` is owner/admin/member, and `bot_id` is the bot itself.

## Installation

With NB-CLI:

```bash
nb plugin install nonebot-plugin-onebot-luckperms
```

Or with pip:

```bash
pip install nonebot-plugin-onebot-luckperms
```

## Prerequisites: Java 21

**This is not something `pip install` alone makes runnable.** Behind the plugin sits an official LuckPerms service, which is a Java application, so one machine needs **Java 21 or newer**. The plugin itself is pure Python, but it cannot work without that backend.

The two modes differ in **where that backend comes from**:

| Mode | Where the backend comes from | What you still do |
|---|---|---|
| `managed` (default) | The plugin downloads and hosts it for you | Install Java 21. The plugin handles the rest. |
| `external` | Your own Standalone + REST extension deployment | Install Java, deploy the service, configure auth. |

The default is `managed`: install Java, configure your admin accounts, and the plugin does the rest. It downloads and verifies the official artifacts in the background and starts a JVM locally, so you never deal with jars, credentials or ports. First start downloads; later starts use the local cache.

`external` fits two cases: you already run a service, or you want the **same permission data shared with a MC server**. The latter is a minority need, but it is supported — both sides read and write one official service, so the configuration stays single.

Either way, **installing Java is your job.** The plugin handles permission forwarding only; setting up the runtime and `PATH` is a prerequisite outside its scope.

## Quick start

**Step 1.** Enable the plugin in your NoneBot project:

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_onebot_luckperms"]
```

**Step 2.** Put your own QQ ID in your private environment file. This is NoneBot's official `SUPERUSERS` field and it defaults to an empty list, so nobody can manage permissions until you fill it in:

```dotenv
# A demonstration ID. Replace it with your own. The default list is empty.
SUPERUSERS=["123456"]
```

Every startup establishes management grants for the accounts on this list, so restart NoneBot after changing it. To point the plugin at a different service address or authentication scheme, edit the [configuration example](.env.example); with the default local connection you do not need to set the backend mode at all.

**Step 3.** Start NoneBot and try it in chat:

```text
/lp help
/lp whoami
```

`whoami` tells you which permission subject (a UUID) your QQ ID maps to. That matters because the official console addresses users by this UUID, not by QQ ID.

## Common commands

Administrators run these directly in chat. The walkthrough below goes from creating a group to granting and checking a permission:

```text
# Create a permission group, then grant a node to that group
/lp group staff create
/lp group staff permission set demo.use true

# Add a user to the group (inherits everything the group has)
/lp user 654321 parent add staff

# Or skip the group and grant a user directly, scoped to one QQ group
/lp user 654321 permission set demo.ban true group_id=987654

# Grant temporarily for 30 minutes, expiring automatically
/lp user 654321 permission settemp demo.ban true 30m group_id=987654

# Revoke that permanent grant
/lp user 654321 permission unset demo.ban group_id=987654

# Check whether someone currently has the permission
/lp check 654321 demo.ban group_id=987654

# The other direction: who currently holds this node
/lp find demo.ban

# The official action log: who changed what, and when
/lp log
/lp log user 654321
/lp log search ban
```

Things that trip people up:

**A permission group is not a chat group.** A permission group is a LuckPerms container for nodes; `staff` in `/lp group staff` is a group name. QQ group numbers only appear in contexts like `group_id=...`, which scope a grant to a particular chat.

**Revoking needs the full context.** `unset` removes only the entry whose contexts exactly match the original node. If you granted with `group_id=987654`, you must pass `group_id=987654` when revoking, otherwise nothing matches and the removal appears to do nothing.

**Removing permanent and temporary nodes are two different commands.** `unset` removes permanent nodes, `unsettemp` removes temporary ones; they are not interchangeable.

**A grant alone does not enforce anything.** A permission node is only a declaration. What actually blocks a feature is the `require()` check inside the business plugin. Plugins that never call it will not be restricted no matter how many nodes you grant.

**"Who holds it" scans storage, not effective permissions.** `/lp find` lists subjects that carry the node directly, groups that carry it directly, and the direct members of those groups. Multi-level inheritance (a group inside a group), wildcards (`demo.*`), and context-scoped grants are all absent — so its answer can disagree with `/lp check`. That is not a bug; they answer different questions. See [the identity and holder-scan contract](docs/identity-and-holder-scan.md) (Chinese).

The Wiki covers further commands, how contexts work, and the editor.

## Protect a command in your own plugin

Register the node in your business plugin's module and attach `require()` to the matcher:

```python
from nonebot import on_command
from nonebot_plugin_onebot_luckperms import register_node, require

register_node("demo.use", "Use the demonstration feature")
demo = on_command("demo", permission=require("demo.use"))
```

`register_node()` only records that the node exists so administrators know what can be granted. **It grants nothing by itself.** Granting still happens in chat:

```text
/lp createuser 654321
/lp user 654321 permission set demo.use true
/lp check 654321 demo.use
```

Replace `654321` with the target QQ ID.

When a node should apply to everyone by default, pass `default=True`:

```python
register_node("demo.use", "Use the demonstration feature", default=True)
```

Startup writes those nodes into the official `default` group — every user inherits it automatically, which makes it the only place that can express a default grant. Three behaviours to know:

- Synchronisation happens once, at startup; changing a declaration needs a restart.
- It only adds, never removes. After dropping a declaration you delete the node in LuckPerms yourself: official nodes carry no owner field, so the plugin cannot tell its own grant from one you added by hand, and deleting would hit yours.
- If you explicitly store that node as `false` in LuckPerms, the plugin leaves your decision alone.

### Mapping subjects and QQ IDs

A subject UUID is `uuid5(namespace, [platform, account])`, so "QQ ID to UUID" needs no lookup at all:

```python
from nonebot_plugin_onebot_luckperms import subject_for_user

subject = subject_for_user("654321")   # local hash, no network
```

The other direction has to read storage. `/lp user <QQ> create` also writes two direct meta nodes for that subject (`meta.platform.*` and `meta.userid.*`); read them back:

```python
from nonebot_plugin_onebot_luckperms import get_backend, read_identity

subject = subject_for_user("654321")
identity = read_identity(subject, await get_backend().get_nodes("user", subject))
# -> ("onebot_v11", "654321"), or None when no identity node was ever written
```

Two rules that matter:

- **Use `get_nodes()` only.** Never read `metadata` from `GET /user/{id}`: that field is inheritance-resolved, so a group-level meta node shows up on every member.
- Older subjects have no identity nodes; `None` is a normal answer, not an error.

### Reverse-lookup who holds a node

`require()` only judges the person currently speaking. To ask who carries a node:

```python
from nonebot_plugin_onebot_luckperms import find_holders

report = await find_holders("demo.ban")
report.users      # uuid -> nodes stored directly on that subject
report.groups     # group name -> groups holding the node directly
report.members    # group name -> that group's direct members
report.subjects   # direct holders plus those groups' members
```

It costs `2 + matching groups` requests, independent of how many subjects hold the node.

**This is a storage scan, not an effective audience.** Multi-level inheritance (a group inside a group), wildcards (`demo.*`), and context-scoped grants are all absent: someone can answer `true` to `/lp check` and still never appear here. Never use it as a gate.

For finer searches, compose them yourself:

```python
from nonebot_plugin_onebot_luckperms import search_users, search_groups, SearchQuery

await search_users(SearchQuery(key="demo.use"))              # exact node key
await search_groups(SearchQuery(key_starts_with="demo."))     # key prefix
await search_users(SearchQuery(meta_key="userid"))            # meta key
await search_users(SearchQuery(group="staff"))                # direct group members
```

**Exactly one** selector may be given (`key` / `key_starts_with` / `meta_key` / `node_type` / `group`): the official parser honours only the first non-empty one and silently ignores the rest, so a second one is refused here instead of quietly disappearing.

These raise `BackendError` (with a `fault`) when the backend is not up; they never return an empty result that pretends nothing was found.

Two more read entry points:

```python
from nonebot_plugin_onebot_luckperms import read_effective_meta, read_actions, ActionQuery

await read_effective_meta(subject)                                  # resolved prefix / suffix / primaryGroup / meta
await read_actions(ActionQuery(page_size=10, page_number=1))        # official action log
```

`read_effective_meta` is the exact opposite of `read_subject_identity`: it is **inheritance-resolved** (official `CachedMetaData`), so it is fine for display and wrong for deciding who somebody is.

### Who can actually use this permission

`/lp find` reads storage, `require()` only judges the current speaker. The layer between them:

```python
from nonebot_plugin_onebot_luckperms import QueryOptions, effective_subjects

matches = await effective_subjects("vrc.ops.alert", QueryOptions(contexts=...))
# {"<subject>": "vrc.ops.*"}      # who, and which key matched
```

It enumerates candidates with official searches - the exact key, every dotted wildcard that covers it (`vrc.ops.*`, `vrc.*`), `*`, and every transitive descendant group of a matching group - then asks the official server about each candidate. **Cost scales with the number of holders, not with the number of subjects.**

`matched_key` is whatever the server reported, so a subject covered only by `vrc.ops.*` stays distinguishable from one holding `vrc.ops.alert` outright. When the server answers true without a node it is `None`; the requested key is never substituted for it.

To tell "never had it" from "explicitly turned it off" (`vrc.ops.alert=false`), ask again for the subjects you care about:

```python
from nonebot_plugin_onebot_luckperms import check_subject

decision = await check_subject(subject, "vrc.ops.alert", QueryOptions(contexts=...))
if decision.result == "false" and decision.node is not None:
    ...   # decision.node.key is the negated node
```

Two limits: candidates do not cover **regex permission nodes** (`r=...`), so a subject whose only grant is one is missed; and the answer is relative to `options`, so another context set can answer differently.

## About 0.2

`0.2` is a breaking rewrite. The memory / SQLite / Redis local permission backends, `get_store`, and local `User/Group` evaluation have all been removed, and old data is not read, deleted or migrated automatically.

Back up your old data first, then verify the original semantics in an isolated environment. Migration steps and known limitations are in the migration guide on the Wiki.

**[Full documentation → Wiki](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/English-guide)**

[中文](README.md) · [Releases](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/releases) · [Configuration example](.env.example) · [MIT License](LICENSE)
