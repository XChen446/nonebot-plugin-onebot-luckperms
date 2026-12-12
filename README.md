# nonebot-plugin-onebot-luckperms（OBLP）

![PyPI License](https://img.shields.io/pypi/l/nonebot-plugin-onebot-luckperms)    [![CI](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/actions/workflows/test.yml/badge.svg)](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/actions/workflows/test.yml)    [![Release](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/actions/workflows/publish.yml/badge.svg)](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/actions/workflows/publish.yml)    ![GitHub Release](https://img.shields.io/github/v/release/XChen446/nonebot-plugin-onebot-luckperms)    ![PyPI Version](https://img.shields.io/pypi/v/nonebot-plugin-onebot-luckperms?color=blue)    [![Total downloads](https://api.pepy.tech/personalized-badge/nonebot-plugin-onebot-luckperms?period=TOTAL&units=NONE&left_text=Total%20downloads&left_color=GREY&right_color=BLUE)](https://pepy.tech/projects/nonebot-plugin-onebot-luckperms)

给 NoneBot2 + OneBot v11 机器人用的 LuckPerms 权限库。

**你在 MC 服里怎么管权限，在 QQ 群里就怎么管。** 权限组、继承、上下文、临时节点、轨道、命令写法，全都是同一套 LuckPerms 语义。用过 LuckPerms 的人不用重学，没用过的人学的也是 MC 圈那套现成的东西。

变的是上下文，不是一个新模型：这里的 `group_id` 是 QQ 群号，`role` 是群主／管理员／成员，`bot_id` 是机器人自己。

## 安装

用 NB-CLI 安装：

```bash
nb plugin install nonebot-plugin-onebot-luckperms
```

或者用 pip：

```bash
pip install nonebot-plugin-onebot-luckperms
```
## Star History

<a href="https://www.star-history.com/?repos=xchen446%2Fnonebot-plugin-onebot-luckperms&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=xchen446/nonebot-plugin-onebot-luckperms&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=xchen446/nonebot-plugin-onebot-luckperms&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=xchen446/nonebot-plugin-onebot-luckperms&type=date&legend=top-left" />
 </picture>
</a>

## 开始之前：需要 Java 21

**这不是 pip 装完就能跑的。** 插件背后是一个官方 LuckPerms 服务，它是 Java 程序，所以必须有一台机器上装着 **Java 21 或更新版本**。插件本身是纯 Python，但离不开这个后端。

两种模式的区别是**那个后端从哪来**：

| 模式 | 后端从哪来 | 你还要做什么 |
|---|---|---|
| `managed`（默认） | 插件自己下载并托管，开箱即用 | 装好 Java 21，其余插件包办 |
| `external` | 你自己部署的 Standalone + REST 扩展 | 自己装 Java、部署服务、配鉴权 |

默认就是 `managed`：装好 Java，配好管理员账号，其余插件包办。它在后台下载并校验官方制品，在本机起一个 JVM，jar、鉴权和端口都不用你操心。首次启动会联网下载，之后走本地缓存。

`external` 适合两种情况：你本来就有服务，或者你要让这份权限**同时被 MC 服使用**。后者是少数需求，但插件支持——两边读写同一个官方服务，配置只有一份。

无论选哪种，**Java 都需要你自己装**。插件只管权限转发，装环境和配 `PATH` 都是前置条件。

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

# 反过来查：这个节点现在挂在谁身上
/lp find demo.ban

# 看官方操作日志（谁在什么时候改了什么）
/lp log
/lp log user 654321
/lp log search ban
```

几个容易踩的点：

**这里的「组」和 QQ 群没关系。** 权限组是 LuckPerms 里的权限容器。`/lp group staff` 里的 `staff` 是组名。QQ 群号只出现在 `group_id=...` 这种上下文里，用来限定授权在哪个群生效。

**撤销授权要把上下文写全。** `unset` 只删除上下文和原来那个节点完全一致的条目。当初用 `group_id=987654` 授权的，撤销时也得带上 `group_id=987654`，否则匹配不到，看起来就像删了没反应。

**删除永久节点和删除临时节点是两条命令。** `unset` 删永久的，`unsettemp` 删临时的，不能互换。

**授权了不等于生效。** 权限节点只是一份声明，真正会拦住功能的是业务插件里的 `require()` 检查。没接检查的插件，给再多节点也不会拦人。

**「被谁持有」查的是存储，不是生效。** `/lp find` 列出的是直接把这个节点挂在身上的人、直接挂着它的组，以及这些组的直接成员。多级继承（组套组）、通配符（`demo.*`）、以及带上下文的限定授权都不在结果里——所以它和 `/lp check` 的结论可能对不上。这不是 bug，是两件不同的事。细节见[身份槽与持有者扫描契约](docs/identity-and-holder-scan.md)。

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

如果某个节点应该对所有人默认生效，注册时传 `default=True`：

```python
register_node("demo.use", "使用示例功能", default=True)
```

插件在启动时把这些节点写进官方 `default` 组——LuckPerms 里所有用户都自动继承这个组，所以它是唯一能表达「默认授予」的位置。三点行为约定：

- 只在启动时同步一次，声明变了要重启才生效；
- 只添加、不删除：撤掉某条声明后，LuckPerms 里已有的节点需要你自己删——官方节点没有归属字段，插件分不清哪个是它写的、哪个是你手工加的，自动删会误伤；
- 你在 LuckPerms 里把某个节点显式设成 `false` 时，插件不会覆盖这个决定。

### 主体和 QQ 号怎么互转

权限主体的 UUID 是 `uuid5(命名空间, [平台, 账号])` 算出来的，所以「QQ 号 → UUID」不需要查任何东西：

```python
from nonebot_plugin_onebot_luckperms import subject_for_user

subject = subject_for_user("654321")   # 纯本地哈希，不联网
```

反方向要查存储。`/lp user <QQ> create` 会同时给这个主体写入两个直接 meta 节点（`meta.platform.*` 和 `meta.userid.*`），读回来即可：

```python
from nonebot_plugin_onebot_luckperms import get_backend, read_identity

subject = subject_for_user("654321")
identity = read_identity(subject, await get_backend().get_nodes("user", subject))
# -> ("onebot_v11", "654321")；没写过身份节点则是 None
```

两点必须注意：

- **只能用 `get_nodes()` 的结果。** 不要读 `GET /user/{id}` 里的 `metadata`——那个字段是继承展开的，组上挂的 meta 会出现在每个成员身上。
- 早期用户没有身份节点，返回 `None` 是正常情况，不是错误。

### 在插件里反查「谁有某个权限」

`require()` 只判断当前说话的人。要问某个节点挂在谁身上：

```python
from nonebot_plugin_onebot_luckperms import find_holders

report = await find_holders("demo.ban")
report.users      # uuid -> 直接挂在身上的节点
report.groups     # 组名 -> 直接挂着这个节点的组
report.members    # 组名 -> 该组的直接成员
report.subjects   # 直接持有者 + 这些组的成员
```

成本是 `2 + 匹配组数` 次官方请求，跟持有者数量无关。

**它是存储扫描，不是「有效受众」。** 多级继承（组套组）、通配符（`demo.*`）、上下文限定都不在结果里——有人 `/lp check` 是 `true`，却永远不会出现在这里。别拿它当门禁。

要自己组合更细的搜索：

```python
from nonebot_plugin_onebot_luckperms import search_users, search_groups, SearchQuery

await search_users(SearchQuery(key="demo.use"))              # 节点 key 完全相等
await search_groups(SearchQuery(key_starts_with="demo."))    # 前缀
await search_users(SearchQuery(meta_key="userid"))           # meta 键
await search_users(SearchQuery(group="staff"))               # 组内直接成员
```

五个选择器**只能给一个**（`key` / `key_starts_with` / `meta_key` / `node_type` / `group`）：官方只认第一个非空的，剩下的静默忽略，所以多给会被直接拒绝而不是悄悄少一个过滤条件。

这些查询在后端没起来时抛 `BackendError`（带 `fault`），不会返回空结果冒充「查无此人」。

另外两个读接口：

```python
from nonebot_plugin_onebot_luckperms import read_effective_meta, read_actions, ActionQuery

await read_effective_meta(subject)                                  # 有效 prefix / suffix / 主组 / meta
await read_actions(ActionQuery(page_size=10, page_number=1))        # 官方操作日志
```

`read_effective_meta` 和 `read_subject_identity` 恰好相反：它是**继承展开后**的有效值（官方 `CachedMetaData`），所以能用来做展示，不能用它判断「这个人是谁」。

### 查「谁真的能用这个权限」

`/lp find` 查的是存储，`require()` 只查当前说话的人。中间这一层是：

```python
from nonebot_plugin_onebot_luckperms import QueryOptions, effective_subjects

matches = await effective_subjects("vrc.ops.alert", QueryOptions(contexts=...))
# {"<主体>": "vrc.ops.*"}      ← 谁 + 命中哪条键
```

它先用官方搜索枚举候选——精确 key、各级点分通配符（`vrc.ops.*`、`vrc.*`）、`*`，以及命中组的全部下游组成员——再对每个候选问一次官方判定。**成本跟持有者数量成正比，不跟总用户数成正比。**

`matched_key` 是官方报回来的命中节点，所以被 `vrc.ops.*` 覆盖的人和显式授权的人一眼就能分开。官方答 true 但没给节点时它是 `None`，**不会拿你请求的 key 顶替**。

要区分「本来就没权限」和「明确关掉了」（`vrc.ops.alert=false`），对关心的人再问一次：

```python
from nonebot_plugin_onebot_luckperms import check_subject

decision = await check_subject(subject, "vrc.ops.alert", QueryOptions(contexts=...))
if decision.result == "false" and decision.node is not None:
    ...   # decision.node.key 就是那条拒绝节点
```

两条边界：候选集覆盖不到**正则权限节点**（`r=...`），只挂正则的人会漏；结果相对 `options` 而言，换个上下文答案可能不同。

## 关于 0.2

`0.2` 是一次破坏性重构。以下内容已移除：memory / SQLite / Redis 本地权限后端、`get_store`、本地 `User/Group` 求值。旧数据不会被自动读取、删除或迁移。

升级前请备份旧数据。升级后请在隔离环境核对原版语义。迁移步骤和已知限制见[迁移与限制](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/迁移与限制)。

**[完整文档 → Wiki](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki)**　·　[安装与配置](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/安装与配置) · [权限接入](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/权限接入) · [聊天管理](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/聊天管理)

[English](README_EN.md) · [版本变更](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/releases) · [配置样例](.env.example) · [MIT License](LICENSE)
