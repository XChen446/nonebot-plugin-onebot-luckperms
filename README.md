# nonebot-plugin-onebot-luckperms（OBLP）

[![Total downloads](https://api.pepy.tech/personalized-badge/nonebot-plugin-onebot-luckperms?period=TOTAL&units=NONE&left_text=Total%20downloads&left_color=GREY&right_color=BLUE)](https://pepy.tech/projects/nonebot-plugin-onebot-luckperms)

给 NoneBot2 + OneBot v11 机器人用的 LuckPerms 权限库。

它本身不实现权限引擎。插件把你接好的官方 LuckPerms 服务搬到聊天里。

权限的解析、继承、上下文匹配、临时节点和持久化，都由官方服务负责。插件只做转发和展示。这样 LuckPerms 里的配置和游戏服务器里是同一份，不会出现两套规则。

```bash
pip install nonebot-plugin-onebot-luckperms
```

## 开始之前：需要 Java 21 和一个官方 LuckPerms 服务

**这不是开箱即用的 pip 装完就能跑的东西。** 官方 LuckPerms 是 Java 程序，所以跑它的机器上必须有 **Java 21 或更新版本**。插件本身是纯 Python，但它离不开这个 Java 后端。

两种模式的区别只是 Java 装在哪台机器上：

| 模式 | Java 在哪 | 谁来装 |
|---|---|---|
| `external`（默认） | 在你已经跑着的 LuckPerms 服务那台机器上 | 你自己，插件不管也不检查 |
| `managed` | 在跑 NoneBot 的这台机器上 | 你自己，插件启动时检查版本，低于 21 就中止 |

无论选哪种，**装 Java 都需要你自己来做**。插件只管权限转发，装环境、配 `PATH` 都是前置条件，不属于它的职责。

插件也不内建权限存储，必须连上跑着的官方 LuckPerms。服务怎么部署、怎么和插件对接，见[安装指南](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/安装与配置)。

## 快速开始

**第一步**，在 NoneBot 项目里启用插件：

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_onebot_luckperms"]
```

**第二步**，在私有环境文件里填上你自己的 QQ 号。这个变量是 NoneBot 官方的 `SUPERUSERS`，默认是空名单，不填就没有人能管理权限：

```dotenv
# 演示用的号码，换成你自己的。默认名单为空。
SUPERUSERS=["123456"]
```

插件每次启动都会按这个名单给对应账号建立管理授权。改完要重启 NoneBot 才生效。

要换服务地址或鉴权方式，请改[连接配置样例](.env.example)。如果用的是默认的本机连接，后端模式这一项不用填。

**第三步**，启动 NoneBot，在聊天里执行：

```text
/lp help
/lp whoami
```

`whoami` 会告诉你自己的 QQ 号对应哪个权限主体（一个 UUID）。这很有用，因为官方控制台认的是这个 UUID，不是 QQ 号。

## 常用命令

管理员直接在聊天里执行即可。下面从建组、授权、查询走一遍：

```text
# 建一个权限组，然后给这个组授予节点
/lp group staff create
/lp group staff permission set demo.use true

# 把用户加入这个组（继承组里的全部权限）
/lp user 654321 parent add staff

# 也可以绕过组，直接给某个用户授权，只在这个 QQ 群生效
/lp user 654321 permission set demo.ban true group_id=987654

# 临时授权 30 分钟，到期自动失效
/lp user 654321 permission settemp demo.ban true 30m group_id=987654

# 撤销那条永久授权
/lp user 654321 permission unset demo.ban group_id=987654

# 查一下某人现在有没有这个权限
/lp check 654321 demo.ban group_id=987654
```

几个容易踩的点：

**这里的「组」和 QQ 群没关系。** 权限组是 LuckPerms 里的权限容器。`/lp group staff` 里的 `staff` 是组名。QQ 群号只出现在 `group_id=...` 这种上下文里，用来限定授权在哪个群生效。

**撤销授权要把上下文写全。** `unset` 只删除上下文和原来那个节点完全一致的条目。当初用 `group_id=987654` 授权的，撤销时也得带上 `group_id=987654`，否则匹配不到，看起来就像删了没反应。

**删除永久节点和删除临时节点是两条命令。** `unset` 删永久的，`unsettemp` 删临时的，不能互换。

**授权了不等于生效。** 权限节点只是一份声明，真正会拦住功能的是业务插件里的 `require()` 检查。没接检查的插件，给再多节点也不会拦人。

更多命令、上下文写法和编辑器用法见 Wiki。

## 给自己的插件加权限检查

在业务插件的模块里注册节点，并把 `require()` 挂到匹配器上：

```python
from nonebot import on_command
from nonebot_plugin_onebot_luckperms import register_node, require

register_node("demo.use", "使用示例功能")
demo = on_command("demo", permission=require("demo.use"))
```

`register_node()` 只是登记一个节点名，让管理员知道有这么个权限可授，**它本身不授予任何权限**。授权还是在聊天里做：

```text
/lp createuser 654321
/lp user 654321 permission set demo.use true
/lp check 654321 demo.use
```

把 `654321` 换成目标 QQ 号即可。

## 关于 0.2

`0.2` 是一次破坏性重构。以下内容已移除：memory / SQLite / Redis 本地权限后端、`get_store`、本地 `User/Group` 求值。旧数据不会被自动读取、删除或迁移。

升级前请备份旧数据。升级后请在隔离环境核对原版语义。迁移步骤和已知限制见[迁移与限制](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/迁移与限制)。

**[完整文档 → Wiki](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki)**　·　[安装与配置](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/安装与配置) · [权限接入](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/权限接入) · [聊天管理](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/聊天管理)

[English](README_EN.md) · [配置样例](.env.example) · [MIT License](LICENSE)
