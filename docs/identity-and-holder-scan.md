# 身份槽与持有者扫描契约

> **这是内部实现契约，不是用户文档。**
>
> 本文规定「一个权限主体对应哪个平台账号」以及「某个节点被谁持有」这两件事在本插件里怎么写、怎么读、以及**不允许**怎么用。里面的依据全部来自官方源码，改动前请先复核引用。
>
> - 想**使用**插件：看 [README](../README.md) 和 [Wiki](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki)。
> - 想**接入权限**：看 [README 的接入章节](../README.md#给自己的插件加权限检查)。

**官方服务是唯一真源。本插件只做存储读写，不计算继承、权重、上下文或通配符。**

## 上游依据

全部针对锁定提交 `luckperms/rest-api @ 5ca1495e...`（见 `backend/client.py` 顶注）与 `standalone/versions.py` 的 `_REST` 引脚。以下均为该提交的实际源码，不是 OpenAPI 描述：

| 事实 | 出处 |
| --- | --- |
| `GET /user/{id}` 的 `metadata` 是 `user.getCachedData().getMetaData()`，**继承展开后的有效元数据** | `bind/UserSerializer.java` `Model.from` |
| 该字段由 `MetadataSerializer` 落成 `metaData.getMeta()`（每键取第一个值） | `bind/MetadataSerializer.java` |
| `GET /user/{id}` 的 `nodes` 是 `user.getNodes()`，**只有直接节点** | `bind/UserSerializer.java` |
| `parentGroups` 是 `getInheritedGroups(QueryOptions.nonContextual())`，**传递闭包** | `bind/UserSerializer.java` |
| `/user/search`、`/group/search` 走 `userManager.searchAll(matcher)`，匹配**存储里的节点** | `controller/UserController.java` `search` |
| 五个参数只有**第一个非空**的生效，顺序 `key → keyStartsWith → metaKey → type → group`，其余静默忽略 | `model/SearchRequest.java` `parse` |
| `group=<名字>` 被拼成 `NodeMatcher.key("group." + 名字)`，无额外校验 | 同上 |
| `type` 不接受 `permission`，只接受其余七种节点类型 | 同上 |
| `PATCH /user/{id}` 只写 `username`，且不调用 `messagingService.pushUserUpdate` | `controller/UserController.java` `update` |
| 节点类端点（增删改）都会推一次用户更新 | 同上 `nodes*` |
| `/user/lookup?username=X` 回显查询串本身；`?uniqueId=Y` 在用户无 username 时返回 404 | `controller/UserController.java` `lookup` |

`meta.<键>.<值>` 的切分由官方 core 的 `Node.builder(key)` 完成（`bind/NodeDeserializer.java` 只是把 `key` 交给它），**不在 rest-api 仓库内**。因此本插件不依赖具体切分规则。

## 身份槽

`adapter/identity.py`。

- **写入**：`identity_nodes(user_id, platform)` 产出两个直接 meta 节点——`meta.platform.<平台>` 与 `meta.userid.<账号>`。走 `add_nodes`，不碰 `username`。
- **读取**：`read_identity(subject_id, nodes)`，入参必须是**该主体自己的直接节点**（`get_nodes` 的结果）。
- **自证**：解析出的 `(platform, user_id)` 必须哈希回同一个 subject，否则返回 `None`。冲突的同键重复值同样拒绝，不按顺序挑一个。
- **单段约束**：两半都不能为空、不能含点号、不能含控制字符。这样键永远只有三个点分段，切分规则不参与正确性。

必须遵守：

1. **禁止**用 `GET /user/{id}` 的 `metadata.meta` 做身份读取。它是继承展开的，组上挂一条 `meta.userid.X` 会让该组所有成员都被读成 X。
2. `username` 仍然是 `ob` + UUID 十六进制前缀（`subject_username`），**不承载身份**。它受 16 字符上限约束、属于玩家名命名空间，且 external 模式可能与被共用的 MC 服务端冲突。
3. 存量用户可能没有身份节点（早期创建、或只经节点写入被隐式建档）。`read_identity` 返回 `None` 是正常情况，不是错误。

## 持有者扫描

`core/holders.py`。

`find_node_holders(client, node_key)` 只做三件官方查询：用户直接持有者、组直接持有者、以及每个命中组的直接成员。成本是 `2 + 匹配组数` 次请求，与持有者数量无关。

必须遵守：

1. **禁止**把结果表述成「有效受众」「谁能用」。它是存储扫描。以下情况一律不在结果内：
   - 多级组继承（组套组）：`/group/search` 只找到直接挂着节点的组，`/user/search?group=` 只找直接成员；
   - 通配符（`a.*`、`*`）：`check` 判 true，扫描看不见；
   - 上下文限定（`group_id=...`）与该上下文不匹配的授权——节点会返回，但生效与否取决于上下文。
2. 反过来也成立：结果里的人**未必**真的能通过 `check`（可能是 `false` 值节点）。
3. 响应没有分页，客户端有 2 MiB 上限（`_MAX_RESPONSE_BYTES`）。热点 key 的大结果集会被这条上限拒绝，而不是被截断。

## 搜索选择器

`backend/models.py` 的 `SearchQuery`。

官方只认第一个非空选择器，剩下的静默丢弃。因此这里**要求恰好给一个**：多给一个选择器不是「取交集」，而是「另一个被无声忽略」，那会让调用方误以为过滤生效了。

## 消费者查询方法

`queries.py` 是这些读操作唯一的公开入口，全部从包根导出：

| 函数 | 官方端点 | 语义 |
| --- | --- | --- |
| `find_holders(node_key)` | `/user/search` + `/group/search` | 直接持有者、直接持有组、这些组的直接成员；`2 + 组数` 次请求 |
| `search_users(query)` | `/user/search` | 单个选择器的存储搜索 |
| `search_groups(query)` | `/group/search` | 同上，返回组 |
| `lookup_user(username=/unique_id=)` | `/user/lookup` | `{uniqueId, username}`，或 `None`（官方 404） |
| `read_subject_identity(subject_id)` | `/user/{id}/nodes` | `(platform, user_id)`，或 `None` |
| `read_effective_meta(subject_id, kind="user")` | `/user\|group/{id}/meta` | 继承展开后的 prefix / suffix / primaryGroup / meta |
| `effective_subjects(node_key, options)` | `/user/search` + `/group/search` + 逐主体 `permission-check` | `{主体: 命中的 key}`，只含官方答 `true` 的 |
| `check_subject(subject_id, node_key, options)` | `/{kind}/{id}/permission-check` | 单个主体的完整判定，`node` 含 key、上下文和过期 |

必须遵守：

1. 后端未初始化时**抛 `BackendError`**（`fault.category == "not_initialized"`），不返回空结果。空列表只表示「官方说没有」，这两种情况不能被同一个返回值糊在一起。
2. 不缓存、不求值。每次调用都打官方；`find_holders` 内部串行，成本随匹配组数增长。
3. `lookup_user` 的 `?username=` 命中也只证明映射存在（官方回显你传的串）；`?uniqueId=` 在目标 username 为空时返回 404，所以 `None` 是正常答案，不是故障。
4. `read_effective_meta` 是这条线上**唯一**故意返回继承展开值的读取（官方 `CachedMetaData`）。它和 `read_subject_identity` 必须分开用：前者用于展示（前缀、后缀、主组），后者用于认人。混用等于把组上的 meta 当成所有成员的身份。
5. `effective_subjects` 是**唯一**会逐主体求值的入口，但它不在本地求值：候选由存储搜索枚举（精确 key、各级点分通配符、`*`、命中组的全部下游组成员），真值来自官方 `permission-check`。`matched_key` 取自官方返回的 `node`，官方没给就是 `None`，**禁止用请求的 key 顶替**。正则权限节点（`r=...`）不在候选内，只挂正则的主体查不到；结果相对 `options` 而言。候选超过 `max_groups` / `max_subjects` 时抛 `EnumerationLimitError`，不返回部分结果。

操作日志的读取契约见 [action-log.md](action-log.md)。

## 验收

真机验收在 `tests/test_official_integration.py`，需要 `OBLP_INTEGRATION_URL` / `OBLP_INTEGRATION_API_KEY` / `OBLP_INTEGRATION_ALLOW_WRITES=1`：

- `test_search_scans_stored_nodes_only_not_effective_permissions`：继承与通配符让 `check` 为真，而扫描结果为空。
- `test_identity_meta_is_direct_only_while_resolved_meta_inherits`：组上挂的 meta 出现在成员的 `metadata.meta` 里，但**不**出现在该成员的 `get_nodes` 里——这是禁止读 `metadata` 的直接证据。
- `test_meta_identity_search_returns_the_exact_stored_node`：`metaKey` 搜索能回读，且键恰好两段、可被 `read_identity` 合并自证。
