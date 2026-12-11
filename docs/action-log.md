# 操作日志读取契约

> **这是内部实现契约，不是用户文档。**
>
> 依据 `luckperms/rest-api @ 5ca1495e...` 的 `ActionController.java` 与 `ActionRequest.java`，不是 OpenAPI 描述。

**官方是唯一真源。这里只读，不写日志。**

## 两个必须照抄的官方行为

### 过滤器只有第一个生效

`ActionRequest.parseFilter` 按 `source → user → group → track → search` 顺序取**第一个非空**的参数，其余静默忽略；一个都没有则 `ActionFilter.any()`。

所以 `ActionQuery` 接受**至多一个**过滤器。多给不是「求交集」，而是「另一个无声消失」——那会让调用方以为筛过了。

### 分页必须成对

`ActionController.get` 里：

```java
if (pageSize == null && pageNumber == null) { 全量 }
else if (pageSize == null) { 400 "pageSize query parameter is required when pageNumber is provided" }
else if (pageNumber == null) { 400 "pageNumber query parameter is required when pageSize is provided" }
```

只给一个会拿到一个**纯文本 400**（不是 JSON）。`ActionQuery` 在本地就拒绝这种组合，不让它变成一次注定失败的请求。

## 参数对照

| `ActionQuery` 字段 | 官方参数 | 校验 |
| --- | --- | --- |
| `source` | `source` | 规范 UUID |
| `user` | `user`（按目标用户筛） | 规范 UUID |
| `group` | `group` | 单个安全路径段 |
| `track` | `track` | 单个安全路径段 |
| `search` | `search`（匹配来源名、目标名、描述） | 非空、无控制字符 |
| `page_size` | `pageSize` | 正整数，必须与 `page_number` 同时给 |
| `page_number` | `pageNumber` | 正整数，必须与 `page_size` 同时给 |

`source`/`user` 在客户端就按 UUID 校验：官方 `parseUuid` 用的是 Jackson，畸形值会被异常处理器转成 400，与其让一次请求白跑，不如本地拒绝。

## 响应

`{entries: [Action], overallSize: int}`。`Action` 的必填字段是 `source`、`target`、`description`；`timestamp` 可选，`target.uniqueId` 可选（track 目标没有 UUID）。`target.type` 只接受 `user` / `group` / `track`。

**`overallSize` 的语义随分页变化**：不分页时它是 `list.size()`（就是返回条数）；分页时才是官方记录的总数。`/lp log` 始终带分页，所以它看到的一直是总数。

## 不包装的部分

`POST /action`（向日志写入一条记录）不包装：让聊天机器人往权限审计日志里塞条目，会污染「谁改了什么」这条证据链。

## 已知边界

- 操作日志本身要在后端启用（LuckPerms 的 `action-log` 配置）。没启用时接口仍然存在，结果通常为空——所以「空结果」和「没启用」在 API 层面分不开，`/lp log` 的输出同时提示这两种可能。
- 响应受客户端 2 MiB 上限约束；不分页地拉全量在大数据集上会被这条上限拒绝，而不是被截断。
