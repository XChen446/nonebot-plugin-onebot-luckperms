# nonebot-plugin-onebot-luckperms（OBLP）

[![Total downloads](https://api.pepy.tech/personalized-badge/nonebot-plugin-onebot-luckperms?period=TOTAL&units=NONE&left_text=Total%20downloads&left_color=GREY&right_color=BLUE)](https://pepy.tech/projects/nonebot-plugin-onebot-luckperms)

NoneBot2 + OneBot v11 的官方 LuckPerms 权限库。
官方服务负责权限计算、继承、上下文和持久化。

```bash
pip install nonebot-plugin-onebot-luckperms
```

插件需要官方 LuckPerms 服务。
服务部署和连接配置见[安装指南](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/安装与配置)。

## 快速开始

1. 在 NoneBot 项目中启用插件。

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_onebot_luckperms"]
```

2. 在私有环境文件中填写管理员账号。

```dotenv
# 演示账号，替换为自己的 QQ 号。默认名单为空。
SUPERUSERS=["123456"]
```

插件在启动时给名单中的账号建立管理授权。
修改名单后重启 NoneBot。
如果服务地址或鉴权不同，修改[连接配置](.env.example)。
使用默认连接时，无需填写后端模式。

3. 启动 NoneBot，在聊天中查看命令。

```text
/lp help
/lp whoami
```

## 常用命令

管理员在聊天中执行：

```text
# 创建权限组并给组授权
/lp group staff create
/lp group staff permission set demo.use true

# 将用户加入权限组
/lp user 654321 parent add staff

# 单独给用户授权，限定聊天群
/lp user 654321 permission set demo.ban true group_id=987654

# 临时授权 30 分钟
/lp user 654321 permission settemp demo.ban true 30m group_id=987654

# 撤销永久授权
/lp user 654321 permission unset demo.ban group_id=987654

# 检查权限
/lp check 654321 demo.ban group_id=987654
```

代码块中的注释不属于聊天命令。
将示例账号和群号替换为实际目标。
权限组不是聊天群。
删除节点时，带上原节点的完整上下文。
`unset` 删除永久节点，`unsettemp` 删除临时节点。
授权节点需要业务插件用 `require()` 检查才会限制对应功能。

更多命令、上下文和编辑器用法见 Wiki。

## 给插件添加权限检查

在业务插件模块中定义匹配器：

```python
from nonebot import on_command
from nonebot_plugin_onebot_luckperms import register_node, require

register_node("demo.use", "使用示例功能")
demo = on_command("demo", permission=require("demo.use"))
```

注册节点不授予权限。
管理员在聊天中给目标账号授权：

```text
/lp createuser 654321
/lp user 654321 permission set demo.use true
/lp check 654321 demo.use
```

将 `654321` 替换为目标 QQ 号。

**[使用文档 → Wiki](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki)**

[安装与配置](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/安装与配置) · [权限接入](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/权限接入) · [聊天管理](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/聊天管理)

警告：`0.2` 是破坏性重构。
旧数据和接口迁移见[迁移指南](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/迁移与限制)。

[English](README_EN.md) · [配置样例](.env.example) · [MIT License](LICENSE)
