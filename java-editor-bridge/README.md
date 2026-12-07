# 官方 LuckPerms 信任与实时编辑扩展

这是一个 Java 扩展，把「官方编辑器链接 → 网页生成应用码 → 聊天里提交」这条链路补回来。扩展不复制任何一套引擎。官方的权限计算、节点解析、编辑器数据生成、bytebin 会话登记和存储，仍然全部由 LuckPerms 自己负责。

它适用的版本很窄，只有官方的 **Standalone 5.5.15** 和 **Standalone 5.5.93**，各自构建出 `lp-5.5.15` 和 `lp-5.5.93` 两个精确产物。每个 Jar 都是对着一个官方版本编译的，**但它不再拒绝其他版本的引擎**：版本对不上时记一条 `profile_mismatch` 诊断并继续加载，进入缺残态。这样做的理由是这个 Jar 只承载编辑器那 5 个端点，拒绝加载会把整个编辑器功能拿走，而不是只拿掉真正不兼容的那几个；真不兼容时调用期会抛 `LinkageError`，由 `BridgeError` 分类成 `internal_version_incompatible` 返回，不会静默成功。工具链用 Java 25 编译，产物是 Java 21 字节码。运行时不做反射回退。依赖库也不打包，LuckPerms 的公共 API 和内部实现同样不打包。

扩展走原版的正规路径。它不调用默认的 `WebEditorSession.open` 应用通道。实时连接复用原版传输装饰器，只有握手和签名沿用原版，change-request 统一走受控终审。手动应用码这条老路仍然可用。扩展不提供控制台命令端点。

## 构建和测试

构建需要本机准备好两份固定输入，分别放在 `.cache`（对应 5.5.15）和 `.cache`（对应 5.5.93）里，每份都包含 `luckperms-standalone.jar` 和 `luckperms-internal.jar`。内部 Jar 从前者里的 `luckperms-standalone.jarinjar` 提取出来。

build 会校验官方版本常量，并确认嵌入的 Jar 与 internal 的 SHA256 一致；标签和实际版本对不上时直接拒绝。官方运行时里重定位过的 okhttp/okio 来自同一个隔离 LuckPerms 的 `data/libs`，在这里只当作编译 classpath 使用。

```powershell
# 工作目录为项目根；只构建，不部署。
./java-editor-bridge/build.ps1 -LpVersion 5.5.15 -LpCache .cache
./java-editor-bridge/build.ps1 -LpVersion 5.5.93 -LpCache .cache
# 默认就选上面这两个缓存；也可以用 -OfficialLibs 指向同一个官方隔离运行时的 libs。
# 或者 -IsolatedContainer oblp-latest-acceptance，只 docker cp 编译依赖，不启动也不部署生产。
# 可选 Maven package。六个 test main 由 build.ps1 先行执行；别把 Surefire 的 0 tests 当成通过证据。
./java-editor-bridge/build.ps1 -LpVersion 5.5.93 -Maven
```

产物是 [5.5.15 精确 Jar](<target/lp-5.5.15/editor-bridge-1.0.0-lp-5.5.15.jar>) 和 [5.5.93 精确 Jar](<target/lp-5.5.93/editor-bridge-1.0.0-lp-5.5.93.jar>)。两个 profile 的 classes、compile-libs、test-classes 完全分开，**不允许把两个版本的官方 Jar 混进同一个 classpath**。

根清单 [extension.json](<src/main/resources/extension.json>) 声明入口类 `org.oblp.editorbridge.EditorBridgeExtension`。这个类必须交给官方 extension loader，构造参数是 LuckPerms 实例。

这里有个时序上的坑值得先说清楚：扩展的加载早于初始数据加载。所以内部的 plugin handle 被推迟到健康检查或业务请求时才去读取那个已经存在的 `default` 组。数据还没就绪时，扩展返回 `healthy:false` 或 503。它自己不建组，也不轮询补数据。

## 配置

| 环境变量 | 默认 | 含义 |
|---|---|---|
| OBLP_EDITOR_BRIDGE_KEY | 必填 | 服务间 Bearer 密钥，不会写进日志 |
| OBLP_EDITOR_BRIDGE_LISTEN | 127.0.0.1 | 容器里可以显式设成 0.0.0.0 |
| OBLP_EDITOR_BRIDGE_PORT | 8081 | TCP 端口 |
| OBLP_EDITOR_BRIDGE_TIMEOUT | 30 | 请求与操作的期限（秒），取值 1 到 120 |

所有端点，包括健康检查，都要求 `Authorization: Bearer ...`，校验时对 SHA-256 固定长度摘要做恒时比较。POST 要求 `application/json`，body 上限 1 MiB，并且会拒绝重复的 JSON 字段、NaN，以及嵌套深度超过 32 的请求。资源是固定有界的：有界线程池和队列、256 个会话上限、900 秒 TTL、500 个 holder 上限。

这个服务是明文 JDK HttpServer。它只应该跑在 loopback 上或者受控的容器网络里。要远程接入，必须由运维明确配上 TLS 代理和网络访问限制。禁止直接暴露到公网。

**关于信任边界**：持有密钥的 NoneBot 服务有权委派 owner UUID、botId 和本次上下文。所以这不是一个面向终端用户的 Bearer 令牌，也不能把密钥泄露给终端用户。Sender 不是 console、UUID 不是 console 的情况下，任何 performCommand 一律拒绝。创建和应用会各自独立地加载用户、刷新官方 cachedData，并按 `QueryOptions.contextual(contexts)` 查询当前权限。

## HTTP 协议

`GET /health` 返回 `{healthy:bool, version:"2", luckPermsVersion:"实际官方 metadata 版本", profile:"lp-5.5.15" 或 "lp-5.5.93", mode:"trust_realtime"}`。这里的 `profile` 是编译期选择，`version` 是协议版本，两者不能互相替代。**`profile` 的后缀版本和 `luckPermsVersion` 不一致时，这个桥在缺残态运行**：能用的端点照常服务，不兼容的端点返回 `internal_version_incompatible`。客户端要照这个判断，不能把版本一致当成唯一的可用条件，也不能把缺残态当成完全兼容。只认 5.5.15 的旧客户端，同样不能因为协议版本仍是 2 就宣称已经兼容新版。

`POST /v1/editor/sessions`：

```json
{"owner":"12345678-1234-1234-1234-123456789012","botId":"10001","contexts":[{"key":"server","value":"qq"}],"scope":{"type":"user","id":"12345678-1234-1234-1234-123456789012"},"knownPermissions":["example.node"]}
```

scope 可以是 `global`（不带 id）、`user`（UUID 作为 id）或 `group`（现有规范化小写组名作为 id）。用户和组都仅限已存在的持有者；`global` 包含现有 users/groups 以及 owner，但排除保留组；超过 500 个就拒绝。响应形如：

```json
{"sessionId":"officialBytebinKey","url":"https://luckperms.net/editor/officialBytebinKey","expiresAt":1900000000,"scope":{"type":"global"},"snapshot":{"holders":[{"type":"group","id":"default","nodes":[{"type":"permission","key":"example.node","value":true,"context":{"server":"qq"}}]}],"tracks":[]}}
```

`expiresAt` 和节点 expiry 都是整数 epoch 秒。snapshot 里的节点由官方 `NodeJsonSerializer` 生成；context 是官方对象，值要么是字符串，要么是字符串数组。

`POST /v1/editor/apply` 的 body 是 `{sessionId, code, owner, botId, contexts}`。两种 code 都只允许 ASCII 字母数字、长度 1 到 128。owner 和 bot 必须与会话一致，本次 contexts 可以变化，**官方授权会按本次情况重新判定**。代码本身不是授权凭据，所以 manual proposal 可以没有 signature；但它必须匹配一个已登记、且尚未完成的官方 remote session。

成功或结果不确定时返回 HTTP 200，body 是 `{sessionId, status:"applied"|"no_changes"|"partial"|"unknown", changes:整数, retryable:false}`。注意 `changes` 是预检时计划增删的节点数，**不是 partial/unknown 情况下已经持久化的变更数**。拒绝时返回 `{status:"rejected", error:{code,message}}` 加上 400/401/403/404/405/409/410/413/415/503 等状态码。应用超时返回 unknown，不会自动重试，因为后台可能已经完成了。

## Trust 与实时事件

`POST /v1/editor/trust` 绑定 sessionId、owner、botId 和当前 contexts，并重新检查 `luckperms.trusteditor`。nonce 严格沿用原版的 `xxxx-xxxx` 小写十六进制格式。`POST /v1/editor/events` 返回该绑定会话的有界事件、currentSessionId 和 expiresAt。Python 侧每 2 秒在创建会话的那个聊天里监听。它按当前聊天回显，不冒充私聊。

在原版 HELLO 之前，先 pin 住 nonce、generation 和公钥。非 HELLO 的消息则验证原始 msg 签名。首次 trust 只精确处理持久化的 `lp-editor-key`，wire/effective 双基线不会忽略其他 meta。followup 会重新生成并登记 scope 与完整 baseline，只有读回成功才算 signed applied。出错、部分完成或结果未知时都不假装成功，半初始化的 close 也掩盖不了最初的错误。

历史上确实做过真实验收。用原版页面完成 trust、建立签名连接、连续两轮保存，并通过 REST 读到两个节点为 true。聊天侧自动信任提示、本人执行 trusteditor、实时结果回显和官方读回也跑通过。这些属于**旧版本的历史证据**，不能拿来声称新版本也已完成。

当前的 build 会对每个版本显式运行 BridgeTests、RealtimeSafetyTests、ProfileTests 和 AbiLinkageTests。新版独立完成了真实页面 trust 两轮实时与官方读回，另有 7 项语义、3 个 scope 手动和 12 项安全验证。这不是把旧版证据搬过来充数。这些验收的原始记录没有随仓库提供。可复现的证据是 CI 里那六个 Java 测试套件加精确 ABI 校验。

## 整批预检和实际应用

1. 只接受固定且已核实的 payload 字段：`sessionId`、`changes`，以及空的删除数组。holder 只接受 `type,id,nodes` 三个字段。未知 schema、重复 holder、新 holder、删除操作、track 编辑一律拒绝。
2. 全部 baseline 都必须和本次官方 storage load 得到的正常节点集合一致，否则返回 409。未修改的 holder 也算在 baseline 里。调用原版 apply 之前会再比对一次。session 从 ready 到 applying 用锁防止重放，整个桥接 apply 是串行的。
3. 官方 `NodeJsonSerializer` 按 key 判定实际类别，而不是相信 JSON 里写的 type。保留组，以及任何指向它的 inheritance 增删、上下文、value、expiry 改动，都拒绝。未改动的受保护节点和 metadata 可以原样保留。
4. 每个实际增删的节点都独立要求精确权限。user/group 用 permission set/unset/settemp/unsettemp，parent 用 add/remove，group 用 setweight/setdisplayname。首阶段只接受这几种改动。一旦涉及其他 meta/prefix/suffix 类别，或者出现临时/false 继承、weight、display 节点，就拒绝。未改动的可以保留。

   每个变更按实际的 CommandPermission 调用官方 `checkModifyPerms`。permission 和 parent 还会调用 `checkContext`、`checkGroup(holder)`、`checkArguments`（key 或 parent group），parent 另外校验目标组的 membership。最终授权复查走同一整套检查。创建操作按 USER_EDITOR/GROUP_EDITOR/EDITOR 校验 `checkViewPerms` 和 `checkGroup`，避免把受限制组的信息上传出去。
5. 最后才调用原版 `new WebEditorResponse(code, payload).apply(plugin, sender, null, "lp", false)`。官方这条 void 路径会吞掉部分保存异常，所以不能凭返回值认定成功。随后读取节点。只有已经符合预期的 holder 才显式做 official save、await、再 readback。所有 holder 都匹配且官方会话 completed，才算 applied/no_changes，否则是 partial/unknown。

   失败之后不会重新执行整个响应。二次 save 也不是补救手段。首次 storage load 可能已经丢弃了未保存的内存更改，救不回原版吞掉的那次保存异常。确认不了就必须报 unknown。

## 测试与运行边界

构建脚本会执行六组 Java 测试以及精确 ABI 校验，测试结果以对应 CI 作业为准。单元级的故障注入**不等于**公网编辑器端到端验收，这两件事别混。

外部控制台、REST 客户端和其他实例都不受桥接锁保护。编辑应用期间应保持单写入者。这里不承诺跨 holder 的事务、全局 CAS 和自动回滚。权限应用出现 partial/unknown 时禁止重放。

官方 bytebin 客户端会先解析远程 JSON。桥只能检查解析后的数据，没法据此保证原始响应里没有重复键。
