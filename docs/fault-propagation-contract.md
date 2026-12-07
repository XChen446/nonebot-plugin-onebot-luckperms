# 故障、操作结果与诊断传递契约

> **这是内部实现契约，不是用户文档。**
>
> 本文写给要修改本插件的人：它规定故障如何分类、操作结果如何表述、诊断信息如何在不泄露凭据和远端正体的前提下跨层传递。里面的「必须」「禁止」是给实现把关的约束，不是给使用者看的操作说明。
>
> - 想**使用**插件：看 [README](../README.md) 和 [Wiki](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki)。
> - 想**部署**后端：看 [配置样例](../.env.example) 和[安装指南](https://github.com/XChen446/nonebot-plugin-onebot-luckperms/wiki/安装与配置)。
> - 想**接入权限**：看 [README 的接入章节](../README.md#给自己的插件加权限检查)。
>
> 改动任何涉及 `Fault` / `OperationResult` / `format_fault` / `write_attempted` 的代码之前，先读完本文，并跑通文末的验收用例。

**必须保留 bool/fail-closed、官方权限真源及已确认终态。未知写入禁止自动重试、重放或回滚。**

## 最小接口与故障字段

| 接口名（共享类型仅放在 `nonebot_plugin_onebot_luckperms/faults.py`，不依赖传输或 NoneBot） | 约定 |
| --- | --- |
| `Fault(category, phase, source, status=None, code=None, attempts=None, requests=None, retry_after=None, reason=None)` | 不可变；无原异常、message、response、URL、身份或凭据字段；计数是非负整数。`reason` 仅本地诊断，见下。 |
| `CheckResult(allowed, decision_results, fault=None)` | allowed 为 bool；decision_results 为本次已验证的 true/false/undefined 不可变映射；fault 不授予权限。 |
| `OperationResult(outcome, write_attempted, completed_steps=(), fault=None, secondary=(), delivery="pending")` | 不可变安全快照；secondary 为 Fault 元组；delivery 仅 pending/sent/failed；不装原响应或聊天内容。 |
| `check_permission_result(bot, event, node_key, contexts=None)`；`get_check_result()` | 前者返回 CheckResult；后者只返回当前精确绑定的检查，缺失/歧义返回 None。 |
| `EditorSessionManager.open_result/trust_result/apply_result` | 参数分别与现有 open/trust/apply 相同；返回 OperationResult；旧方法继续返回 str，由同一次结果渲染，不执行第二次业务。 |
| `OperationTracker`（内部）；`format_fault(fault, result=None)`；`report_fault(fault, result=None)` | tracker 显式传入 handler/嵌套 helper，记录实际步骤；format 返回消息 key，report 输出安全结构化日志，不调用异常 str/repr。 |

- `require/require_any/require_all/check_permission` 继续返回原 Permission/bool；`get_context()`、LPContext 和 NoneBot 原生组合语义不变。any/all 的任一所需检查故障仍整次 fail-closed，不短路掩盖故障。
- 正常 false/undefined：fault=None，保留官方 decision，反馈正常权限拒绝。backend/resolver 缺失：not_initialized；identity 验证/解析：identity；provider/上下文验证或超时：context；配置错误：configuration；其它检查内部错误：internal。
- bool/str facade 只投影同一次核心执行，不重复 check/open/trust/apply，不各写一套捕获逻辑；核心内部可另持已验证展示数据用于旧 str 输出，诊断类型不装展示内容。get_check_result 不是 LP 授权证据；绑定 task/bot/event/permission/matcher，新检查先清旧值，取消/失败不留旧快照，歧义组合清空；本次失败诊断仅绑定当前调用并可安全记录。子任务只向本次检查盒回传，不新增通用 observer/event 框架或重复状态机。
- 既有错误类、继承、位置参数和 `.status` 不变；只增补可选 `.fault`。`BridgeHTTPError(status, *, code=None, fault=None)` 兼容旧调用；code 只能是已归一化值。
- category 白名单：`not_initialized, identity, context, transport, backend_auth, authorization, http, protocol, internal, arguments, configuration, filesystem, integrity, compatibility, unavailable`；未知本地异常用 internal，不解析异常字符串。
- `reason` 是**本地诊断词表**，与线上 `code` 完全分离：它不上线、不参与授权、不证明写边界，也不参与 `BRIDGE_FAULT_CODES` 的 HTTP/route/phase 配对校验。白名单为 `service_unavailable, session_missing, session_foreign, session_superseded, session_terminal, session_expired, session_applying, session_limit, argument_invalid, target_reserved, preread_empty`；默认 None。它的唯一用途是让本地调用方和测试在**不匹配人类可读聊天文案**的前提下，区分 category/phase/code 完全相同但成因不同的失败。新增本地成因时扩充此白名单，禁止复用或篡改桥的 `code` 词表。
- source 白名单：`adapter, rest, bridge, command, bootstrap, artifact, java, message, lifecycle`；phase 白名单：`initialize, identity, context, permission_check, read, preread, write, remove, add, open, trust, apply, verify, events, followup, download, validate, cache, java_probe, spawn, health, send, message_load, close, cleanup`。
- status 只接受非 bool 的 100–599 整数；无 HTTP 状态为 None。源头分类和实际 phase 向上传递；调用者补齐缺失字段，不用命令名、HTTP 方法或异常文本重判。POST permission-check/events 按逻辑只读。

## 桥新旧响应与安全降级

路由缩写：H=`GET /health`，O/A/T/E=`POST /v1/editor/sessions|apply|trust|events`；W={O,A,T}，R={H,E}。以下集合是精确允许集合，未列组合降级，不靠字符串前缀推断。
- 保持既有字节/事件数量/JSON 深度防护、重复键/非有限数/类型检查及 sessionId/URL/scope/TTL/nonce/browser/generation 绑定校验。受控 code 语法为 `[a-z][a-z0-9_]{0,63}`；不保存或展示 error.message。新字段不授权，不能代替官方权限/签名或持久化确认。
- 采用可选字段兼容，不另建版本协议：非2xx及O/A/T的旧响应完全无 `outcome/writeAttempted/fault/secondary`、error.phase；新响应必须同时具备outcome/writeAttempted，类型分别为下表 outcome 和严格 bool；半套新字段、矛盾字段或非法组合属于 protocol。H不增补；E只增补fault/secondary，不要求outcome/writeAttempted。Java writeAttempted是已跨官方写边界；Python本地调用边界表示“可能发送”，不能因远端缺字段改回未写。

| 响应 | 精确允许字段（? 为可选；沿用既有字段校验） | 归约规则 |
| --- | --- | --- |
| 非2xx旧 | `status="rejected", error={code,message?}` | status 是旧展示标签，不是未写证明；只使用下方旧安全拒绝集合。 |
| 非2xx新 | 旧字段 + `outcome,writeAttempted`；`error` 增加必需 `phase`；顶层 `secondary?` | 按组合表判定；不新增 error.message 内容；首 fault 取 error，secondary 不改主结果。 |
| O：200/201 | 既有 `sessionId,url,expiresAt,scope,snapshot?,realtime?`；新增加 `outcome="completed",writeAttempted=true,secondary?` | 创建确认完成；后续 cleanup/send 故障不能再次 open。 |
| A：200 | 既有 `sessionId,status,changes?,retryable?,newSessionId?,expiresAt?,followupFailed?`；新增加 `outcome,writeAttempted=true,fault?,secondary?` | status 仍 applied/no_changes/partial/unknown；outcome 分别 completed/completed/partial/unknown；retryable 若有只能 false。 |
| T：200 | 既有 `sessionId,status`；新增加 `outcome,writeAttempted,fault?,secondary?` | 旧 trusted→completed，旧 rejected→unknown（不能证明零副作用）；新 trusted→completed/true，rejected→rejected/false，partial→partial/true，unknown→unknown/true。 |
| E：200 | 既有 `sessionId,currentSessionId,events,expiresAt`；新增顶层 `secondary?`；单事件只可在既有字段上增加 `fault?,secondary?` | 不新增事件 outcome/writeAttempted；应用终态由既有事件 type 决定，连接与次级故障分开归约。 |
| H：200 | 既有健康字段，禁止上述结果增补 | 仅健康读取，不产生写结果。 |

`fault`/`secondary` 成员只允许 `{code,phase}` 两个必需字符串；code 从下表，phase 从所在路由允许集合。secondary数组最多8项，fault不可为null；未提供用None/空元组。非2xx fault.status取实际HTTP；200/event内fault.status=None（200不是底层故障状态），source=bridge，category按code映射；不新增category/status/原异常/response/nonce字段。新200 A/T partial/unknown必须提供fault；旧响应缺fault时本地合成unavailable + apply/trust、code=None。completed只允许secondary。非2xx/O/A/T/E顶层secondary仅允许 internal_failure/backend_unavailable + cleanup/close；A额外允许下述followup_failed事件的followup集合。A的newSessionId和expiresAt必须成对且仅completed可用，followupFailed若有只可true且仅completed；与新generation的既有绑定检查不变。

| code 精确集合 → category | 非2xx HTTP | 路由/phase 允许集合；200或事件使用限制 |
| --- | --- | --- |
| unauthorized→backend_auth | 401 | H/O/A/T/E，initialize；只用于非2xx写前拒绝 |
| invalid_request/body_too_large/method_not_allowed/unsupported_media_type/not_found→http | 分别400/413/405/415/404 | H/O/A/T/E，initialize；只用于非2xx写前拒绝 |
| bridge_busy/bridge_closed/operation_cancelled→unavailable | 503 | O/A/T/E，initialize；只用于非2xx未入写边界；排队取消禁止取消已开始工作 |
| permission_denied/argument_permission_denied→authorization | 403 | O:open；A:apply；T:trust；E:events；非2xx；followup 次级可用 phase=followup |
| session_identity_mismatch→authorization；unknown_session/session_expired/session_not_ready→http | 分别403；404/410/409 | A:apply；T:trust；E:events；非2xx写前拒绝 |
| proposal_session_mismatch/scope_expansion/protected_inheritance/structural_edit_forbidden/node_edit_unsupported/trust_meta_tampered→authorization | 403 | A:apply；只用于非2xx写前拒绝 |
| protected_group→authorization；holder_not_found/holder_limit→http | 分别403；404/413 | O:open；protected_group另允许 A:apply；只用于非2xx写前拒绝 |
| official_session_unavailable→http；invalid_nonce/invalid_nonce_format→authorization/http；stale_generation→http | 分别409；403/400；409 | 分别A:apply；T:trust；E:events；只用于非2xx写前拒绝 |
| snapshot_conflict→http；holder_missing→http；socket_unavailable→unavailable | 分别409；409或503；409或503 | A:apply或verify；T:trust或verify；O:open（holder_missing/socket_unavailable）；写后仅允许 verify；禁止仅凭code断言未写 |
| trust_side_effect_conflict→http；trust_readback_failed→unavailable；trust_rejected→authorization | 分别409；503；403 | T:verify；非2xx unknown/true或200 partial/unknown fault，绝不 rejected/false |
| backend_not_ready/backend_unavailable/bytebin_unavailable/engine_closed/session_limit/unsupported→unavailable；internal_version_incompatible/incompatible_bytebin_key→compatibility；internal_failure→internal | 503 | O:open；A:apply或verify；T:trust或verify；E:events；H:health；200 A/T主fault限 apply/trust/verify；次级限 followup/cleanup/close（H无次级） |
| operation_timeout→unavailable | 504 | O:open；A:apply；T:trust；E:events；200 A unknown fault允许 apply；仅观察超时，绝不未写证明 |

最小实例：T写前409为 `{"status":"rejected","outcome":"rejected","writeAttempted":false,"error":{"code":"snapshot_conflict","phase":"trust"}}`；同code写后409改为 outcome="unknown"、writeAttempted=true、phase="verify"。A的200部分完成为 `{"sessionId":"Ab12","status":"partial","outcome":"partial","writeAttempted":true,"fault":{"code":"backend_unavailable","phase":"verify"},"retryable":false}`；对应事件为 `{"type":"partial","fault":{"code":"backend_unavailable","phase":"verify"}}`，其后closed只改变连接状态。

表中每组code和HTTP按“分别”一一对应，斜线枚举取集合；不允许表外组合。`BRIDGE_FAULT_CODES` 只含表内code，未列 socket code/attempt_limit 等安全降级，不作为授权/终态依据。非2xx新：写前行允许 rejected/false（W）或 not_started/false（R）；可能写前/写后行在W的 open/apply/trust phase 仅允许 rejected/false（源头确证未写）或 unknown/true（观察未确认），verify 仅 unknown/true；200 partial 只来自明确部分持久确认。R 失败永远 not_started/false，不能声称未知业务写。operation_timeout 在W只允许 unknown/true、在E仅 not_started/false；W普通内部失败若无法证明未写也只能 unknown/true。旧标签 status="rejected" 在新 unknown 响应中保留兼容但不作主结果依据。

- **旧桥安全拒绝集合**：仅接受严格合法旧 error schema，且以下精确 route+HTTP+code：全部W的401 unauthorized、400 invalid_request、413 body_too_large、405 method_not_allowed、415 unsupported_media_type、404 not_found、503 bridge_busy/bridge_closed/operation_cancelled；A/T的403 permission_denied/session_identity_mismatch、404 unknown_session、410 session_expired、409 session_not_ready；A另有403 argument_permission_denied/proposal_session_mismatch/scope_expansion/protected_group/protected_inheritance/structural_edit_forbidden/node_edit_unsupported/trust_meta_tampered、409 official_session_unavailable；T另有403 invalid_nonce、400 invalid_nonce_format、409 socket_unavailable；O另有403 permission_denied/argument_permission_denied/protected_group、404 holder_not_found、413 holder_limit。这些才归 rejected；无需旧phase字段。
- 旧T的 snapshot_conflict/holder_missing/trust_rejected/trust_side_effect_conflict/trust_readback_failed、所有W的超时/其它503、无code或未知code不在安全拒绝集合：一律unknown，保留合法HTTP，不重发；T同snapshot_conflict写前/写后必须由新 phase/writeAttempted 区分。R错误仅是读取故障，不升级为写unknown。
- 未知顶层/嵌套字段、错类型、非法HTTP/code/route/phase、半套新字段、200 status/outcome矛盾：不接收其code/边界/终态，保留合法HTTP，产生protocol故障；本次W若可能发送则unknown，未调用W则not_started。未知code本身降级http（有HTTP）或protocol（200/event），不相信其它结果字段；已确认的先前终态不变。
- 事件fault仅允许 partial/unknown：code限 backend_unavailable/internal_failure/internal_version_incompatible/snapshot_conflict/holder_missing，phase=verify或apply；rejected连接事件可带 authorization code（permission_denied/argument_permission_denied）、phase=apply；followup_failed仅secondary，code限 permission_denied/argument_permission_denied/bytebin_unavailable/session_limit/engine_closed/backend_unavailable/internal_failure/internal_version_incompatible，phase=followup；closed仅secondary，code限 internal_failure/backend_unavailable，phase=cleanup或close。其它事件禁止fault/secondary；旧事件未带fault时用本地安全通用原因。E顶层secondary只指轮询/关闭自身，不推断应用结果；partial/unknown事件可附上述cleanup/close secondary。先完整验证批次再归约；applied已确认完成、partial/unknown已确认终态不会被closed/rejected/followup_failed或畸形下一批覆盖；后续仅记录secondary/连接停止，禁止重放。
- REST 401/403 是后端凭据/接口授权故障，不是聊天用户拒绝；桥401 unauthorized是bearer鉴权，桥403委托/argument/scope/保护拒绝不是凭据错误。404仅明确实体读取是目标不存在，health/route/session不冒充实体缺失。
- 日志/聊天只接收受控字段、结果、整数计数和固定本地文案；禁止原 response/message、凭据、nonce/apply code、未审核URL、任意异常字符串/堆栈/对象格式化。已验证业务数据保持既有展示；会话URL/验证码仅在既有发起者聊天流程展示，不进入故障诊断。

## 业务结果、取消与次级失败

| outcome | 证据要求与行为 |
| --- | --- |
| `not_started` | 尚未越过可能发送业务写入的边界；写前授权/参数/预读失败均在此；明确保证没有写入。 |
| `rejected` | 官方正常拒绝或受控写前拒绝已确认；不能只凭任意 4xx/远程 status="rejected" 推断。 |
| `completed` | 本次逻辑读已验证，或写/无变更已按官方契约确认；202 sync 只确认接受，不声称传播完成。 |
| `partial` | 已确认至少一部分完成、整体未确认完成；保存 completed_steps，不声称跨实体事务。 |
| `unknown` | 写边界后缺少足够确认，包括传输/协议/观察失败；即使 changes=0 也不表示零写入。 |

- OperationTracker 只记录实际请求/写入/确认边界；fault 类别不等于 outcome，相同 HTTP/code 在不同阶段不能强推未写或已写，无法确认仍 unknown。`write_attempted` 不由 HTTP 方法决定；completed_steps 只列已确认阶段。确认读完成不能掩盖后续写失败；成功无匹配节点可 completed 且 write_attempted=False。
- 非原子替换：预读失败→not_started；删除明确拒绝→rejected，禁止添加；删除未知→unknown，禁止添加；删除确认后添加明确拒绝→partial，添加未知→unknown 并保留 remove；无删除时添加明确拒绝仍 rejected。禁止自动回滚/重做。
- 取消仍原样传播 asyncio.CancelledError，不变成普通失败。写前取消保持未写并释放本次占用；写边界后取消为 unknown/禁重放；已收到 completed/partial/unknown 后取消 send/close/cleanup 不改业务结果。Java 不取消已开始的官方写入，排队未开始取消可确认未写。
- outcome 与连接/会话状态分开；closed、rejected 连接事件、followup_failed 和聊天失败只能更新连接/次级诊断，不能把先前 applied/no_changes/partial/unknown 改成 failed/rejected。partial/unknown 禁同次重放；后续新 generation 只由已验证成功 followup 绑定。
- trust 调用官方信任元数据写入前置 write_attempted；写后 readback/授权刷新/基线观察失败为 unknown（若有明确部分确认则 partial），不能提示“肯定未信任”，不能自动再 trust。open 创建后送达失败也不再创建。
- 首个业务 fault 保留；finally/close/unlink/release 再失败加入 secondary 并安全记录。若无首错，cleanup 失败作为该清理操作的 fault；不能撤销已验证下载/缓存发布或业务终态。迟到 retained task 结算必须有可见安全诊断，不能只取 exception() 或追加到已返回列表。
- send 是独立出口：先固定业务结果，再发送；send 的 RuntimeError/ValueError 均仅标 delivery=failed、phase=send。最多报告送达故障，不经业务 catch 重分类，不再执行业务、不循环发送错误消息。

## 完整调用链与分层责任

| 调用链 | 必须保留的信息 |
| --- | --- |
| Permission/check → identity → collect_contexts → REST check → matcher/管理授权 | 官方 decision 与 Fault 分离；内部检查故障有来源/phase，不能退回 SUPERUSER 本地授权。 |
| admin handler → dispatch/别名 → entity/permission/parent/track helper → 预读 → remove/add/write → REST → format → send | 一次 tracker 穿过嵌套调用；逻辑只读、真实写边界、已确认步骤、实体读取提示与 delivery。 |
| editor handler → open/trust/apply_result → authorize/context → Python bridge → Java HTTP/队列 → 官方引擎/存储校验 → 结果/事件 → send | 源头 code、phase、边界和四态；Java 负责官方授权/写入/校验，Python 不评估或应用编辑 payload。 |
| RealtimeEditor → 官方 apply/verify → followup/cleanup/closed → events → Python listener → send | 同次业务终态单调保留；owner/bot/session/generation 校验不减弱，closed 与业务结果分离。 |
| _init → managed.start → bridge release/OCI/cache → Java probe/spawn → bridge/REST health → rebuild_envsuperusers → messages → 发布 backend/manager/命令 | fatal status、阶段和来源；仅完整启动发布；下载无总截止，健康等待沿用既有有限启动窗口与允许重试。 |
| init/start 首错或 shutdown → 全部 owned closers → retained cleanup/进程确认退出/租约释放 → report_fault | 首错/取消保留，兄弟清理均尝试，原 deadline 不重置，pending 不冒称 closed，迟到失败可见。 |

消息配置读取/YAML/默认导出失败使用 configuration/filesystem + message_load；安全日志不含原 YAML 问题行、路径或异常文本。旧消息 key 可加载，新 fault key 只兼容增补，非法模板安全回退。
保持内建 SUPERUSERS 组每次正常启动强制重建/核验、命令存在、保留组不可手改；绝不新增跳过 bootstrap 的开关、兜底授权或本地权限真源。
保持精确 LP profile/ABI 校验、官方 OCI/JAR digest/大小校验、缓存命中重验及原子发布；桥固定 GitHub 权威/mirror-first/退避与凭据限源规则不变，下载禁止增设总截止。
保持 java_utilities 的 Java 供应/属性查询、显式 Java 命令、仅 owned handle/进程组关闭和确认退出后租约释放；不采集/记录原 JVM stdout/stderr。
不扩展 TLS、连接性能或编辑支持范围。

## 可验证验收用例（实现后逐项断言）

以下均需调用真实生产入口，并配合受控故障注入。只提取函数、做静态搜索或写单态测试，都不能替代调用链验证。日志捕获断言受控字段，且不含秘密。写调用计数断言不重试。
- A1：false/undefined→bool False、fault=None；无 backend/resolver、identity/provider/config/timeout、REST HTTP/协议/内部故障→False 且分类/phase 可区分；any/all 某检查 true 后另一个故障仍 False。
- A2：两个并发 bot/event、NoneBot checker 子任务、后续 matcher、单个/歧义 OR：诊断和 LPContext 分别精确绑定，无授权证据泄漏；取消原样传播。
- A3：完整 _handler 执行 `identity/whoami`、`user/group … permission info/check`、`parent info`、tree、track info；注入读失败及读成功后 send ValueError，分别是读 fault 与 delivery fault，不是未知写或参数错误；REST permission-check POST 仍只读。
- A4：permission/parent/track 与用户 delete/promote/demote 的 get_nodes/get_group/get_track 预读失败→not_started，后续写计数为 0；目标缺失与 health/route/session 404 区分。
- A5：替换 remove 明确 401/403/其它拒绝、传输未知；remove 完成再 add 拒绝/未知；无 selected 直接 add 拒绝；断言类别、completed_steps、rejected/partial/unknown 及禁止添加/回滚/重放。
- A6：admin create/delete/sync、editor open/trust/apply 已确认 completed/partial/unknown 后 send RuntimeError/ValueError：结果保留、delivery=failed、业务只执行一次、不发送误导的 write_unknown/invalid_arguments。
- A7：覆盖 REST 401/403、桥 401 unauthorized，以及 403 委托/argument/scope/保护/nonce、409 conflict。从真实 Java HTTP 经 Python 解析、consumer、chat/log，验证上表所有允许组合和旧安全拒绝集合。覆盖无 code、未知 code、半套新字段、HTTP/route/phase/outcome/writeAttempted 矛盾、未知字段/重复键/超限。禁止据任意拒绝标签推断未写。
- A8：200 partial/unknown 及其事件携带受控主 fault，completed+followup 故障携带 secondary。同批构造 `unknown+closed`、`partial+closed`、`applied+followup_failed+closed`，再发下一批 closed/畸形 fault/旧 generation/foreign owner。沿 Java→validate_events→listener 验证：保留来源、终态禁重放，次级故障不覆盖主结果，越界批次不污染当前结果。
- A9：把同一个 409 snapshot_conflict 分别注入 trust 写前和写后。新桥应区分 trust/rejected/false 与 verify/unknown/true，旧桥两种情况都是 unknown。另测官方 trust 写后 readback/刷新失败、旧 200 rejected、新 200 partial/unknown fault、观察超时。全程沿 Java→Python→聊天验证：不假称未生效，也不再次 trust。
- A10：写前取消、写调用中取消、确认结果后 send 取消、Java 队列未开始取消/在途写观察超时；断言原取消控制流、边界、终态及零自动重放。
- A11：下载/cache/loader 主错后 unlink/output.close/锁 release 再错；managed start 主错后内部 cleanup 再错；首错保留且次错可见；发布完成再 cleanup 失败不抹掉已验证完成。
- A12：覆盖 init/shutdown 多个 closer、重复取消、deadline 后迟到失败、迟到 spawn/reap/租约释放。断言安全诊断可见，首错/原 deadline/所有权都保留，且不因为取了 `exception()` 就误称清理完成。
- A13：输入消息 YAML 问题行、Bearer/URL query/恶意 code/browser、异常 `__str__`/`__repr__` 陷阱。断言 chat/log 不含原 payload/凭据/堆栈，配置安全回退，诊断事件隔离，合法业务展示和旧 key 保持有效。
- A14：复跑下列回归：adapter/context/commands/messages、editor bridge/sessions/commands/realtime、lifecycle/standalone/process/cache/download/retry/java_probe/envsuperusers。两种受支持 LP profile 的 Java 边界/存储/生命周期测试都要通过。测试诊断脚本禁止当作生产日志。
