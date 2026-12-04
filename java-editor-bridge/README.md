# 官方 LuckPerms 信任与实时编辑扩展

仅支持官方 Standalone **5.5.15** 与 **5.5.93**，分别构建 `lp-5.5.15` 与 `lp-5.5.93` 精确产物。每个 Jar 只接受自己的实际 LP 版本，其他版本及错配 profile 均拒绝。Java 25 工具链编译为 Java 21 字节码。不含运行时反射回退，不包含 LuckPerms 公共 API、内部实现或依赖库。

此扩展恢复「官方编辑器链接 → 页面生成 apply code → 聊天提交」所需的 HTTP 服务。官方权限计算、节点解析、编辑器生成、bytebin 和存储仍是唯一引擎。不调用默认 WebEditorSession.open 应用路径；实时连接用原版传输装饰器，仅握手/签名复用原版，change-request统一受控终审。手动应用码仍支持。 不提供控制台命令端点。

## 构建和测试

固定本机输入分别来自 `.cache`（5.5.15）与 `.cache`（5.5.93），均包含 `luckperms-standalone.jar`、`luckperms-internal.jar`；内部 Jar 从前者的 `luckperms-standalone.jarinjar` 提取。build 校验官方版本常量及嵌入 Jar 与 internal 的 SHA256 一致，拒绝标签与实际版本错配。官方运行时已重定位 okhttp/okio 来自相同隔离 LuckPerms 的 `data/libs`，仅作为编译 classpath。

```powershell
# 工作目录为项目根；只构建，不部署。
./java-editor-bridge/build.ps1 -LpVersion 5.5.15 -LpCache .cache
./java-editor-bridge/build.ps1 -LpVersion 5.5.93 -LpCache .cache
# 默认分别选上述缓存；可覆盖 -OfficialLibs 指向相同官方隔离运行时 libs。
# 或 -IsolatedContainer oblp-latest-acceptance，仅 docker cp 编译依赖，不启动/部署生产。
# 可选 Maven package；六个 test main 先由 build.ps1 执行，不能把 Surefire 0 tests 当通过证据。
./java-editor-bridge/build.ps1 -LpVersion 5.5.93 -Maven
```

产物：[5.5.15 精确 Jar](<target/lp-5.5.15/editor-bridge-1.0.0-lp-5.5.15.jar>)、[5.5.93 精确 Jar](<target/lp-5.5.93/editor-bridge-1.0.0-lp-5.5.93.jar>)。两个 profile 的 classes、compile-libs、test-classes 分开；禁止混合两版本官方 Jar 到同一 classpath。根清单 [extension.json](<src/main/resources/extension.json>) 声明 `org.oblp.editorbridge.EditorBridgeExtension`。必须交给官方 extension loader，构造参数为 LuckPerms。扩展加载早于初始数据加载，因此内部 plugin handle 延迟到健康检查/业务请求读取已存在的 default 组；未就绪时 `healthy:false` 或 503，不创建组、不轮询补数据。

## 配置

| 环境变量 | 默认 | 含义 |
|---|---|---|
| OBLP_EDITOR_BRIDGE_KEY | 必填 | 服务间 Bearer 密钥；不写入日志 |
| OBLP_EDITOR_BRIDGE_LISTEN | 127.0.0.1 | 容器内可显式设 0.0.0.0 |
| OBLP_EDITOR_BRIDGE_PORT | 8081 | TCP 端口 |
| OBLP_EDITOR_BRIDGE_TIMEOUT | 30 | 请求/操作期限秒，1..120 |

所有端点包括健康检查要求 `Authorization: Bearer …`，对 SHA-256 固定长度摘要使用恒时比较。POST 要求 application/json，body 最多 1 MiB；拒重复 JSON 字段、NaN、嵌套深度超过 32。固定有界线程池/队列、256 会话上限、900 秒 TTL、500 holder 上限。此服务是明文 JDK HttpServer；只允许 loopback 或受控容器网络，远程接入必须由运维明确配置 TLS 代理和网络限制，不能暴露公网。

**信任边界：持密钥的 NoneBot 服务有权委派 owner UUID、botId 和本次上下文。** 因而这不是面向终端用户的 Bearer，也不能向终端用户泄露密钥。Sender 非 console、UUID 非 console，任意 performCommand 总是拒绝。创建和应用独立加载用户、刷新官方 cachedData，并按 QueryOptions.contextual(contexts) 查询当前权限。

## HTTP 协议

`GET /health` 返回 `{healthy:bool,version:"2",luckPermsVersion:"实际官方 metadata 版本",profile:"lp-5.5.15"或"lp-5.5.93",mode:"trust_realtime"}`。profile 为编译选择，version 为协议版本，不得互相替代。Python 同伴需支持精确 `(luckPermsVersion,profile)` 配对；旧客户端若只接受 5.5.15，不能仅凭协议仍为 2 就宣称已兼容新版。

`POST /v1/editor/sessions`：

```json
{"owner":"12345678-1234-1234-1234-123456789012","botId":"10001","contexts":[{"key":"server","value":"qq"}],"scope":{"type":"user","id":"12345678-1234-1234-1234-123456789012"},"knownPermissions":["example.node"]}
```

scope 可为 `global`（无 id）、`user`（UUID id）、`group`（现有规范化小写组名 id）。用户/组仅限已存在持有者，global 包括现有 users/groups 与 owner，排除保留组；超过 500 拒绝。响应：

```json
{"sessionId":"officialBytebinKey","url":"https://luckperms.net/editor/officialBytebinKey","expiresAt":1900000000,"scope":{"type":"global"},"snapshot":{"holders":[{"type":"group","id":"default","nodes":[{"type":"permission","key":"example.node","value":true,"context":{"server":"qq"}}]}],"tracks":[]}}
```

expiresAt/节点 expiry 为整数 epoch 秒。snapshot 节点通过官方 NodeJsonSerializer 生成；context 是官方对象（值为字符串或字符串数组）。

`POST /v1/editor/apply`：`{sessionId,code,owner,botId,contexts}`。两种 code 都只允许 ASCII 字母数字 1..128。owner/bot 必须与会话相同，本次 contexts 可变化，**本次官方授权重新判定**。代码不是授权凭据，manual proposal 可以无 signature；必须匹配已登记官方 remote session 且未完成。

成功或不确定的 HTTP 200 响应：`{sessionId,status:"applied"|"no_changes"|"partial"|"unknown",changes:整数,retryable:false}`。changes 是预检计划节点增删数，**不是 partial/unknown 的已持久化变更计数**。拒绝返回 `{status:"rejected",error:{code,message}}` 与 400/401/403/404/405/409/410/413/415/503 等状态。应用超时返回 unknown；不得自动重试，可能后台完成。

## Trust 与实时事件

`POST /v1/editor/trust` 绑定sessionId/owner/botId/当前contexts，并重新检查luckperms.trusteditor；nonce严格原版`xxxx-xxxx`小写十六进制。`POST /v1/editor/events` 返回绑定会话的有界事件、currentSessionId与expiresAt。Python每2秒监听创建聊天，不伪称私聊或动态event上下文。

原版HELLO前pin nonce+generation+公钥；非HELLO验证原始msg签名。首次trust仅精确处理持久化lp-editor-key，wire/effective双基线不忽略其他meta；followup重新生成/登记scope与完整baseline，只有读回成功才signed applied。错误/部分/未知不假成功，半初始化close也不能遮蔽初始错误。

已真实原版页面完成trust、签名连接、连续两轮保存及REST两节点true；实际聊天自动信任提示、本人trusteditor、实时结果回显及官方读回亦通过。额外测试main命令与覆盖边界见[实时验收记录](../REALTIME_EDITOR_VALIDATION.md)。这些既有真实验收属于旧版历史证据，不能迁移声称新版也已完成。当前 build 对每个版本显式运行 BridgeTests、RealtimeSafetyTests、ProfileTests 与 AbiLinkageTests；新版现已独立完成真实页面trust两轮实时及官方读回，另有7项语义、3scope手动与12项安全验证；不是迁移旧版历史证据，见[升级验收](../LATEST_COMPATIBILITY_VALIDATION.md)。

## 整批预检和实际应用

1. 只接受固定已核实 payload 字段 `sessionId`、`changes` 和空删除数组；只接受 holder 的 `type,id,nodes`，未知 schema、重复 holder、新 holder、删除、track 编辑一律拒绝。
2. 全部 baseline（包括未修改 holder）与本次官方 storage load 的正常节点集合一致，否则 409。调用原版 apply 前再次比对。session ready→applying 用锁防重放，整个桥接 apply 串行。
3. 官方 NodeJsonSerializer 按 key 判定实际类别，而不是信任 JSON type。保留组以及指向它的 inheritance 任何增删/上下文/value/expiry 改动拒绝。未改变的受保护节点和 metadata 可原样保留。
4. 每个实际增删节点独立要求精确权限：user/group permission set/unset/settemp/unsettemp；parent add/remove；group setweight/setdisplayname。首阶段改变其他 meta/prefix/suffix 类别，以及 temporary/false inheritance、weight、display 节点拒绝（未改变可保留）。每个变更按实际 CommandPermission 调用官方 checkModifyPerms；permission/parent 另调用 checkContext、checkGroup(holder)、checkArguments(key 或 parent group)，parent 另校验目标组 membership；最终授权复查执行同一完整检查。创建也按 USER_EDITOR/GROUP_EDITOR/EDITOR 校验 checkViewPerms 与 checkGroup，避免受限制组信息上传。
5. 最终调用原版 `new WebEditorResponse(code,payload).apply(plugin,sender,null,"lp",false)`。官方 void 路径会吞部分保存异常，不能按返回认定成功。随后读取节点；仅已符合预期的 holder 才显式 official save、await、再 readback。所有 holder 匹配且官方会话 completed 才 applied/no_changes，否则 partial/unknown。失败后不重新执行整个响应。二次 save 不是恢复机制：首次 storage load 可能已舍弃未保存的内存更改；不能声称能补救原版吞掉的保存异常，无法确认时必须报告 unknown。

## 测试与运行边界

构建脚本执行六组 Java 测试及精确 ABI 校验；测试结果以对应 CI 作业为准。单元故障注入不等于公网编辑器端到端验收。

外部控制台、REST 客户端和其他实例不受桥接锁保护。编辑应用期间应保持单写入者，不承诺跨 holder 事务、全局 CAS 或自动回滚。权限应用的 partial/unknown 结果不得重放。

官方 bytebin 客户端先解析远程 JSON；桥只能检查解析后的数据，不能据此保证原始响应没有重复键。
