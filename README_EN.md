# nonebot-plugin-onebot-luckperms (OBLP)

Official LuckPerms permission library for NoneBot2 and OneBot v11.
The official service handles permission calculation, inheritance, contexts and persistence.

```bash
pip install nonebot-plugin-onebot-luckperms
```

The plugin requires an official LuckPerms service.
See the documentation for service deployment and connection settings.

## Quick start

Enable the plugin in your NoneBot project:

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_onebot_luckperms"]
```

Set administrators in your private environment file:

```dotenv
# Replace this demonstration ID with your QQ ID. The default list is empty.
SUPERUSERS=["123456"]
```

Startup establishes management grants for the configured accounts.
Restart NoneBot after changing the list.
Adjust the [connection settings](.env.example) if your service address or authentication differs.
The default connection does not require an explicit backend-mode setting.

Start NoneBot and inspect the chat commands:

```text
/lp help
/lp whoami
```

## Common commands

Run these commands as an administrator in chat:

```text
# Create a permission group and grant a node
/lp group staff create
/lp group staff permission set demo.use true

# Add the user to the permission group
/lp user 654321 parent add staff

# Grant a user node for one chat group
/lp user 654321 permission set demo.ban true group_id=987654

# Grant temporarily for 30 minutes
/lp user 654321 permission settemp demo.ban true 30m group_id=987654

# Remove the permanent grant
/lp user 654321 permission unset demo.ban group_id=987654

# Check the permission
/lp check 654321 demo.ban group_id=987654
```

Comments in the block are not chat commands. Replace demonstration IDs with actual targets.
A permission group is not a chat group. Removal requires the original node's exact contexts.
`unset` removes permanent nodes; `unsettemp` removes temporary nodes.
A node restricts a feature only when its business plugin checks it with `require()`.

See the Wiki for more commands, contexts and the editor.

## Protect a plugin command

Define the matcher in your business plugin module:

```python
from nonebot import on_command
from nonebot_plugin_onebot_luckperms import register_node, require

register_node("demo.use", "Use the demonstration feature")
demo = on_command("demo", permission=require("demo.use"))
```

Registration does not grant permission. An administrator grants the node in chat:

```text
/lp createuser 654321
/lp user 654321 permission set demo.use true
/lp check 654321 demo.use
```

Replace `654321` with the target QQ ID.

**[Documentation → Wiki](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/English-guide)**

Warning: 0.2 is a breaking rewrite. Read the migration section in the guide before upgrading.

[中文](README.md) · [Configuration example](.env.example) · [MIT License](LICENSE)
