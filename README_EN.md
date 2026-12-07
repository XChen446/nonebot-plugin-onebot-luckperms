# nonebot-plugin-onebot-luckperms (OBLP)

A LuckPerms permission library for NoneBot2 + OneBot v11 bots.

It does not implement a permission engine of its own. Instead it puts the official LuckPerms service you already run into your chat: permission resolution, inheritance, context matching, temporary nodes and persistence are all handled by the official service, and the plugin only forwards requests and renders results. What you configure in LuckPerms stays the single source of truth, so your bot and your game servers never disagree about who is allowed to do what.

```bash
pip install nonebot-plugin-onebot-luckperms
```

## Prerequisites: Java 21 and a running official LuckPerms service

**This is not something `pip install` alone makes runnable.** Official LuckPerms is a Java application, so the machine running it needs **Java 21 or newer**. The plugin itself is pure Python, but it cannot work without that Java backend.

The two modes differ only in which machine that Java lives on:

| Mode | Java lives on | Who installs it |
|---|---|---|
| `external` (default) | The machine already running your LuckPerms service | You. The plugin neither manages nor checks it. |
| `managed` | The machine running NoneBot | You. The plugin probes the version at startup and aborts below 21. |

Either way, **installing Java is your job.** The plugin handles permission forwarding only; setting up the runtime and `PATH` is a prerequisite outside its scope.

The plugin also ships no permission store of its own and must connect to a running official LuckPerms instance. For deploying the service and wiring it to the plugin, see the [installation guide](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/English-guide).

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
```

Things that trip people up:

**A permission group is not a chat group.** A permission group is a LuckPerms container for nodes; `staff` in `/lp group staff` is a group name. QQ group numbers only appear in contexts like `group_id=...`, which scope a grant to a particular chat.

**Revoking needs the full context.** `unset` removes only the entry whose contexts exactly match the original node. If you granted with `group_id=987654`, you must pass `group_id=987654` when revoking, otherwise nothing matches and the removal appears to do nothing.

**Removing permanent and temporary nodes are two different commands.** `unset` removes permanent nodes, `unsettemp` removes temporary ones; they are not interchangeable.

**A grant alone does not enforce anything.** A permission node is only a declaration. What actually blocks a feature is the `require()` check inside the business plugin. Plugins that never call it will not be restricted no matter how many nodes you grant.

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

## About 0.2

`0.2` is a breaking rewrite. The memory / SQLite / Redis local permission backends, `get_store`, and local `User/Group` evaluation have all been removed, and old data is not read, deleted or migrated automatically.

Back up your old data first, then verify the original semantics in an isolated environment. Migration steps and known limitations are in the migration guide on the Wiki.

**[Full documentation → Wiki](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/English-guide)**

[中文](README.md) · [Configuration example](.env.example) · [MIT License](LICENSE)
