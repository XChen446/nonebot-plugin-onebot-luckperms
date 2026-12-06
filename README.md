# nonebot-plugin-onebot-luckperms（OBLP）

[![Total downloads](https://api.pepy.tech/personalized-badge/nonebot-plugin-onebot-luckperms?period=TOTAL&units=NONE&left_text=Total%20downloads&left_color=GREY&right_color=BLUE)](https://pepy.tech/projects/nonebot-plugin-onebot-luckperms)

NoneBot2 + OneBot v11 的 **官方 LuckPerms REST 适配插件**。权限解析、继承、上下文匹配、临时节点和持久化由官方 Standalone 完成，Python 不实现另一套权限引擎。

> **0.2 是破坏性重构。** 不再提供 memory/SQLite/Redis 权限后端、`get_store`、`User/Group` 本地求值或默认角色授权。旧数据不会自动读取、删除或迁移。先备份旧数据，再在隔离环境核对原版语义。
>
> 初始管理员与服务连接配置见[配置样例](<.env.example>)。

English: [README_EN.md](./README_EN.md)

## 快速开始

默认连接已运行的官方 LuckPerms 服务。
后端部署参考[官方 REST 文档](https://github.com/LuckPerms/rest-api)。

```bash
pip install nonebot-plugin-onebot-luckperms
```

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_onebot_luckperms"]
```

1. 打开[配置样例](<.env.example>)。
2. 将所需配置复制到私有环境文件。
3. 替换示例账号和服务凭据。
4. 启动 NoneBot。

配置样例说明全部运行环境变量、默认值和适用条件。
样例也包含初始管理员、编辑桥和可选托管配置。

插件将 OneBot 账号映射为稳定 UUID。
群聊和私聊使用同一主体，群号和角色作为上下文。
使用 `/lp whoami` 查看自己的主体。
官方控制台使用映射 UUID，不能直接使用 QQ 号。

远程服务使用 HTTPS 和鉴权。
启动健康检查失败会阻止初始化。
未定义权限或检查故障会拒绝访问。
插件不缓存授权结果，也不重放未知写入。
跨实例同步参考[官方同步文档](https://github.com/LuckPerms/wiki/blob/master/pages/Syncing-data-between-servers.md)。

## 使用权限入口

```python
from nonebot import on_command
from nonebot_plugin_onebot_luckperms import register_node, require

register_node("demo.ban", "禁言命令", default=False)
ban = on_command("ban", permission=require("demo.ban"))
```

`QueryOptions`采用原版五个默认标志。当前固定REST不能接收空flags数组；关闭继承时只移除 `resolve_inheritance`，保留其他四个标志。健康响应按实际 `healthy` 字段验证，用户创建outcomes保留原版大写枚举，不按有误的OpenAPI示例转换。

注册仅保存发现元数据，不授予权限。`default=True` 会报错；默认授权应在原版 `default` 组配置，可带上下文。旧版普通前缀允许、父键拒绝、任意位置通配符等规则不再作为兼容保证，以原版配置及计算器结果为准。

`require_any("node.a", "node.b")` 与 `require_all(...)` 组合原版单节点结果，不自行解析继承。空节点集合是配置错误。使用 `require(...) | GROUP_ADMIN` 等原生OR组合会显式引入另一条授权路径，不再是只由LuckPerms控制。

### 可信上下文

| 键 | 来源 |
|---|---|
| `platform` | 身份解析器 |
| `user_id` | 外部用户ID |
| `group_id` | 群号，仅群聊 |
| `role` | 实际群角色 owner/admin/member；私聊为member |
| `bot_id` | 当前机器人ID |

自定义provider必须声明非空键集合，不能覆写保留键或其他provider的键，返回键必须已声明。失败或超时拒绝本次授权，不忽略异常后继续grant。

```python
from nonebot_plugin_onebot_luckperms import register_context_provider

class BindProvider:
    context_keys = {"bind"}

    async def __call__(self, bot, event, current_ctx):
        return {"bind": "true"}

register_context_provider(BindProvider())
```

`ContextSet.from_pairs` / `to_pairs`保留同键多值。`to_dict`遇多值拒绝转换，不能悄悄取第一个值。自定义provider是受信代码，应根据可信业务来源产生上下文，不能照抄聊天者自报角色。

### 获取检查证据

```python
from nonebot_plugin_onebot_luckperms import get_context

ctx = get_context()
if ctx:
    print(ctx.subject_id)
    print(ctx.identity.role)
    print(ctx.decisions)
```

`LPContext.decisions`只包含本次实际查询的节点与原版三态结果，不是全部有效权限快照。旧 `ctx.user` 和 `ctx.resolved_nodes` 已删除。

权限封装显式将 NoneBot 子任务证据传回当前 matcher 任务，并校验当前机器人、事件和权限作用域。多个独立 OBLP checker 的 OR 组合没有唯一快照时返回 `None`；仅由原生权限放行时也不提供 OBLP 命中证据。不要手动拆出 checker 重新构造原生 `Permission`，那会丢失证据传递封装。

## 聊天管理边界

`/lp`是对官方REST的受限封装，不是任意原版控制台命令执行器。每次管理授权检查具体操作权限节点，没有本地 `luckperms.*` 兜底；通配符是否匹配由原版决定。

常用操作包括用户/组节点、带上下文的继承节点、临时节点、组权重与显示名、轨道及原版权限检查。具体语法以 `/lp help` 当前实现为准。针对平台用户的目标为裸ID（默认v11）、`platform:<平台>:<id>`或`uuid:<UUID>`。

```text
/lp createuser 123456
/lp user 123456 permission set demo.ban true group_id=987654
/lp user 123456 permission settemp demo.kick false 30m
/lp user 123456 parent add admin group_id=987654
/lp check 123456 demo.ban group_id=987654
```

重复context键表示多值，不会覆盖早先的值。继承使用原版 `group.<name>` 节点，保留其上下文与到期时间。晋升/降级通过原版track端点，不再把轨道名当组名。

需要先删再加的操作不具备跨请求原子性；请求失败后不能宣称整体成功或自动回滚。精确删除保留官方节点属性，空匹配不会触发全量清空。用户列表来自官方unique users，不能当作全量平台注册表。

### 编辑器与不支持的操作

官方REST本身没有editor接口，本项目通过明确版本 **LuckPerms5.5.15／5.5.93 Java扩展桥**调用原版编辑数据生成、bytebin会话登记与应用。支持：

```text
/lp editor
/lp user 123456 editor
/lp group staff editor
/lp trusteditor <页面/聊天提示的 xxxx-xxxx 确认码>
/lp applyedits <官方页面生成的应用码>
```

已在真实官网完成添加节点、保存应用码、Java应用和官方REST读回；global/user/group三种聊天入口也已实际验证。第一阶段只编辑会话中已有用户/组的权限、永久继承、组权重/显示名；不支持创建/删除持有者、track编辑、修改meta/prefix/suffix、临时或false继承/权重/显示名。未变的特殊节点原样保留。**支持原版trust与实时应用**：打开页面后，当前聊天会收到信任确认提示；确认这是本人打开的浏览器，再执行 `trusteditor`。连接建立后网页保存自动经同一受控终审应用并生成后续会话，结果回显当前聊天，可连续编辑。手动 `applyedits` 仍可使用；不是打开默认绕过预检的socket处理器。

### 安装编辑桥

按[Java 扩展指南](<java-editor-bridge/README.md>)安装匹配版本的扩展。
连接配置和凭据说明见[配置样例](<.env.example>)。
未启用编辑桥时，普通 REST 命令仍可用。

### 会话与应用边界

创建和应用均重新查官方权限，逐项参数/上下文/目标组检查；绑定owner UUID+bot。手动应用使用当次聊天上下文；实时连接没有新聊天event，使用创建时固定可信上下文并每次刷新官方权限，不宣称角色/群状态会自动更新。15分钟到期、未知/他人会话、重放、scope扩大、快照变化与保留组/继承变更拒绝。混合批次在写前完整预检。失败或超时结果未知，不盲重试；跨实体应用不是事务，部分应用如实提示。

链接会回显当前聊天，不保证私聊发送，请不要转发。持服务key可委派身份，key必须保密。官网自有服务首页公告不代表上传API停服，实际POST与页面均已验证。

**单写者边界：**编辑应用期间不要从官方控制台、其他REST客户端或其他实例并发修改同一数据。桥接锁不覆盖这些入口，不承诺全局CAS或外部改写原子隔离。配置开启argument-based与组成员限制时也已进行真实拒绝验收。

没有安全直接契约的重命名级联、克隆等也不伪装支持。不要依靠旧版文档中的命令存在性推断此版本能力。

## 从旧版迁移

1. 备份旧SQLite/Redis数据，不在生产环境直接试迁移。
2. 映射用户ID到UUID；将parents/groups转换为原版继承节点。
3. 将权限、否定、上下文和expiry导入隔离官方后端。
4. 核对显式拒绝、通配符、组冲突、临时到期与撤权。不要保留旧默认管理授权错误。
5. 更新依赖旧 `get_store/User/Group/resolved_nodes` 的插件，再切换。

本次不提供静默自动迁移。语义不同的节点必须人工审查，不能按字段相似度宣称无损。

## 开发与验收

```bash
pip install -e ".[test]"
python -m pytest tests -v
```

协议测试和平台测试可以在不运行官方后端时执行，但mock通过不能证明原版语义已经实测。真实集成测试使用单独可写后端和显式写入许可；未配置时会跳过，交付需区分跳过与通过。

真实验收使用空 default 组、默认计算器配置与 H2/SQL 存储的隔离后端。仅测试随机主体与组，并精确清理，不允许指向生产服务。

测试环境变量和隔离前提见[配置样例](<.env.example>)的隔离测试段。
准备好隔离后端后，执行：

```bash
python -m pytest tests/test_official_integration.py -v
```

测试结果以对应提交的 CI 作业为准；外部集成未运行或跳过不算通过。

参考：[官方规格](https://github.com/LuckPerms/rest-api/blob/main/src/main/resources/luckperms-openapi.yml)。

## CI兼容矩阵与隔离压力检查

[统一测试工作流](<.github/workflows/test.yml>)在每次 push、pull_request 触发，不设置分支、标签或路径过滤。GitHub 平台仍会识别 `[skip ci]` 等跳过标记；工作流不能绕过平台规则。Python矩阵通过独立可复用[python-tests工作流](<.github/workflows/python-tests.yml>)分组：3.10/Pydantic1及3.10–3.15/Pydantic2，共七格；与LuckPerms矩阵并列。各格都执行完整源码测试和独立安装检查。CI 不自动发布。

LP5.5.15、5.5.93、真实上游latest与Java21/25组成六格矩阵，聚合测试必须源码、安装轮子及全部格成功。latest每次解析官方快照后实际构建/ABI/运行，未兼容可在CI失败但不会自动扩大生产清单；独立只读探测继续保留。压力定时/all按同三通道运行，只测试自有隔离REST与bridgehealth，不压测官网编辑服务。

CI 使用精确哈希依赖锁，构建和 wheel 安装不二次解析依赖。完整兼容结果以对应提交的 Actions 作业为准，不以工作流配置代替实际执行。托管启动先严格验证桥的官方整体就绪状态，再检查 REST，避免探测尚在注册中的服务；就绪后出现的 500、鉴权失败或畸形健康响应仍立即失败。

全量源码步骤直接生成收集/通过/失败/错误/跳过摘要，Java兼容阶段显示prepare、六suite＋ABI、真实运行与finalize。额外required本地集成为9项无公网门禁，完整28项公网功能套件仅低频显式/每周有预算运行；缺环境、skip、cleanup不确认都不能通过。直接确认的官方公网429／502／503／504阻塞会发出 Python warning，并记录为 `WARN`／未验证，不算测试通过；遇阻塞停止后续请求，不重试写入。普通集成允许以告警结束，正式发布使用 `--require-complete`，仍要求完整28项通过。断言失败、权限错误、未知写入结果及清理失败始终阻断。

运行时下载的只读 GET 对暂态网络错误（包括 RST）使用有限次数退避，不设总下载截止；每操作最多4尝试、整链最多32请求，校验哈希和大小不放宽。独立只读上游探测仍有自己的120秒探测窗口，不限制运行时下载。功能集成跨子进程共享请求预算/冷却，但未确认拒绝语义的上传、apply、trust及未知写入不重试；压测保持429停止。

## 手动发布

在 Actions 中从可信 `master` 工作流运行 [release-and-publish](<.github/workflows/publish.yml>)，选择 `publish_target` 即可。`target_branch` 默认 `master`；`release_tag` 留空时，程序固定该分支 HEAD，沿所有提交父边寻找距离最近的合法版本标签，不按标签创建日期或版本号大小选择。不需要填写 SHA。可填写已有祖先标签作为覆盖；无标签或最近位置存在多个候选时失败。

- `none`：只验证和构建，不创建 GitHub Release 或上传 PyPI；**仍会执行一次有预算的公网28项集成**。
- `PYPI`：验证通过后发布完整 GitHub Release 桥资产，再上传正式 PyPI。
- `testPYPI`：发布完整 GitHub Release 桥资产，再上传 TestPyPI。

发现后冻结标签及其 SHA：即使目标分支 HEAD 在标签之后，也只发布标签对应的代码，不把后续未标记代码冒充该版本。整个过程不创建或移动标签。可信发布工具仍来自默认分支，与待发布源码分离。

同一次运行会重新执行冻结 SHA 的七组 Python、六组 LP/Java、本地真实集成和完整公网集成。无发布权限的构建与 CI 并行，检查包元数据及 SHA-256；发布仍需所有验收、清理和构建成功。发布前再次核对标签；不创建或移动标签，不复用无关提交的 CI 绿灯。构建没有发布权限，发布任务只执行可信默认分支的校验工具与制品上传，不执行标签源码。

需预先配置对应 `pypi` / `testpypi` environment 和 Trusted Publisher，工作流文件名保持 `publish.yml`。GitHub Release 先以草稿上传并校验两个桥 JAR、两个 Python 包和两份制品清单，资产完整可下载后才公开，再允许 PyPI 上传，避免安装时缺桥。发布前的 CI 使用同一源码构建并校验的桥资产，不依赖尚未发布的 Release；这些测试入口不向生产加载器开放任意本地 JAR。

警告：工作流不会覆盖或删除已有 Release。GitHub 支持同标签多个草稿，重跑可能创建新草稿。工作流只校验并公开本次创建输出对应的 Release ID。保留失败草稿，核对原运行的标签、制品摘要和验收结果后单独恢复。

PyPI 与 GitHub Release 不是原子事务。Release 公开后，如果 PyPI 上传失败，保留可用资产并人工恢复。禁止盲目覆盖版本或标签。

## License

MIT
