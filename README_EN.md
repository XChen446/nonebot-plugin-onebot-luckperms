# nonebot-plugin-onebot-luckperms (OBLP)

Official LuckPerms REST integration for NoneBot2 and OneBot v11. Permission calculation and persistence belong to Standalone; Python only adapts platform identity, trusted contexts, permission hooks and supported chat operations.

> **0.2 is a breaking rewrite.** Local memory/SQLite/Redis permission stores, `get_store`, local `User/Group` evaluation, role default grants and the Python decision cache are removed. Existing data is not automatically read, deleted or migrated.
>
> Set official NoneBot `SUPERUSERS` (plural, JSON array). Each startup removes old user memberships and deletes/recreates the reserved `_oblp_builtin_envsuperusers` group, granting `luckperms.*` via context-free inheritance to the current list. The group is exclusively plugin-owned; manual edits are discarded. No `role=superuser` or local authorization bypass exists.

[中文文档](./README.md)

## Connect to the official backend

Set `OBLP_BACKEND_MODE=managed` to download verified official Standalone/REST artifacts and own a local Java process. `OBLP_STANDALONE_VERSION` defaults to the latest release verified by this plugin, currently `5.5.93`; `5.5.15` and `latest-compatible` are explicit selectors, unknown versions fail before download. Java >=21 is required; Docker and a GitHub PAT are not. No Java binaries or generated bridge resources are bundled in Git, wheels or source distributions. The exact-profile editor bridge is downloaded from the stable GitHub Release for the installed plugin version and checked against the fixed repository's HTTPS API asset digest and size; this is GitHub authority, not an independent signature or package-pinned hash. Production and test runs use the same acquisition function: validate a specified local bridge when present, otherwise download it. Workflow download requests authenticate with GH_TOKEN only on the fixed GitHub API origin, never mirrors or asset redirects. Downloads have no total elapsed-time deadline. Transient network errors, including RST, are retried; HTTP 403/429 waits are 20/40/60 seconds, at most three retries, respecting longer Retry-After values. Bridge asset bytes are tried through gh-proxy.org first, then the official source on mirror failure; digests still come from the official API, and no token is sent to the mirror. Missing assets/digests fail explicitly, with no embedded fallback. Managed mode uses private version-bound data, hash-addressed cache, fresh credentials and loopback endpoints, and closes only its owned process. A cleanup deadline never means an unconfirmed process is closed.

`OBLP_BACKEND_MODE=external` remains the default for existing deployments: no download, process startup or external-service shutdown. Run Standalone with the [official REST extension](https://github.com/LuckPerms/rest-api). The inspected REST build uses Java 21. Pin and validate the actual version/image you deploy, persist its data directory, and configure backend authentication. A Minecraft server is not required.

```bash
pip install nonebot-plugin-onebot-luckperms
```

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_onebot_luckperms"]
```

```ini
OBLP_REST_URL=http://127.0.0.1:8080
OBLP_REST_API_KEY=
OBLP_REQUEST_TIMEOUT=10
OBLP_CONTEXT_TIMEOUT=5
```

| Setting | Default | Meaning |
|---|---|---|
| `OBLP_REST_URL` | local port 8080 | REST base URL, including an optional proxy path prefix |
| `OBLP_REST_API_KEY` | empty | Private Bearer credential when backend auth is enabled |
| `OBLP_REQUEST_TIMEOUT` | 10 seconds | HTTP request deadline |
| `OBLP_CONTEXT_TIMEOUT` | 5 seconds | Total identity/provider deadline |

Use HTTPS and authentication across networks. The client does not follow redirects, replay writes or cache decisions. Failed startup health checks prevent initialization. Undefined results, transport/protocol errors, invalid identities and failed context providers deny authorization.

Official caches and cross-instance messaging still need configuration; absence of Python caching is not a distributed consistency guarantee.

## Bootstrap administrator permissions

```dotenv
SUPERUSERS=["123456","onebot:987654"]
```

The plugin reads NoneBot's parsed `driver.config.superusers`. Bare QQ IDs and `onebot:` entries are supported; other adapters are ignored. Startup first removes old user inheritance references, deletes/recreates the reserved group, writes `luckperms.*=true`, and assigns context-free, non-expiring membership only to the current list. Group deletion alone is not assumed to remove user references. Empty lists remove all managed memberships. Other direct/manual grants survive removal. Failed writes abort initialization; the next startup rebuilds again, without a ledger or local grants. Shared-backend instances must use the same list and avoid concurrent startup. Never use or modify the reserved group manually. Plugin commands reject group writes, membership edits and destructive parent/user/track operations affecting protected membership; startup uses its separate internal path. This does not intercept official console/editor or direct REST writes bypassing the plugin. REST credentials need management write access; console bootstrap is unnecessary.

External IDs map to deterministic namespace UUIDs. OneBot v11 private and group events share one subject; role, group and bot IDs remain contexts. In an initialized NoneBot development environment:

```python
import nonebot
nonebot.init(driver="~aiohttp")
assert nonebot.load_plugin("nonebot_plugin_onebot_luckperms") is not None
from nonebot_plugin_onebot_luckperms.adapter.identity import subject_for_user
print(subject_for_user("123456"))
```

Use that mapped UUID in the official console:

```text
lp user <mapped UUID> permission set luckperms.* true
```

Do not pass a QQ number to the official server as a UUID. Generated usernames are display identifiers, not authentication. Explicit official identities in chat use `uuid:<UUID>`; platform references use `platform:<platform>:<id>`.

## Enforce permissions

```python
from nonebot import on_command
from nonebot_plugin_onebot_luckperms import register_node, require

register_node("demo.ban", "Ban command", default=False)
ban = on_command("ban", permission=require("demo.ban"))
```

`QueryOptions` uses the five official default flags. The pinned REST implementation rejects an empty flag array; disable inheritance by removing only `resolve_inheritance` while keeping the other four flags. Health uses the actual `healthy` property, and player-save outcomes retain uppercase official enum names instead of erroneous OpenAPI examples.

Registration is discovery metadata only. `default=True` raises an error. Configure default grants in the official default group, optionally scoped by contexts. Old prefix/deny/glob rules are not preserved; official configured calculators decide.

`require_any` and `require_all` combine individual official results; neither implements inheritance. Empty permission lists are errors. Adding a native OR permission deliberately introduces an independent authorization path.

### Trusted contexts

Reserved keys are `platform`, `user_id`, `group_id`, `role`, and `bot_id`. Providers must declare a nonempty key set, cannot overwrite reserved/provider-owned keys, and must only return declared keys. Provider failure or timeout denies the check.

```python
from nonebot_plugin_onebot_luckperms import register_context_provider

class BindProvider:
    context_keys = {"bind"}
    async def __call__(self, bot, event, current_ctx):
        return {"bind": "true"}

register_context_provider(BindProvider())
```

`ContextSet.from_pairs`/`to_pairs` retain same-key multiple values. `to_dict` rejects lossy conversion. Providers are trusted application code; do not accept user-supplied roles as authoritative.

`get_context()` returns `subject_id`, `identity`, `query_options`, `decisions`, `matched_node`, and `timestamp`. Decisions only contain keys actually checked in this invocation; old `user` and `resolved_nodes` fields are removed.

The permission wrapper bridges checker-child evidence back to the matcher task and validates bot/event/permission scope. Ambiguous OR combinations of independent OBLP checkers return no single snapshot; native-only authorization has no OBLP matched evidence. Do not unpack checkers into a new native `Permission`, which discards the evidence bridge.

## Chat management

`/lp` exposes supported REST operations, not arbitrary console execution. Every operation checks its exact permission node through the same platform adapter; there is no local wildcard fallback.

Use `/lp help` for current syntax. Common operations include users/groups, contextual nodes, temporary permission nodes, permanent inheritance nodes, group weight/display nodes, tracks and official checks. Promotion/demotion uses official track endpoints.

```text
/lp createuser 123456
/lp user 123456 permission set demo.ban true group_id=987654
/lp user 123456 permission settemp demo.kick false 30m
/lp user 123456 parent add admin group_id=987654
/lp check 123456 demo.ban group_id=987654
```

Deletion selects exact context sets and preserves returned node properties; no matches means no write, never an accidental clear. Remove-then-add changes and track updates are not cross-request transactions. Unknown write outcomes require inspection, not blind retry. Official unique-users output is not a complete platform identity directory.

### Official editor bridge

The separately compiled **LuckPerms5.5.15 / 5.5.93 Java extension profiles** restores `/lp editor`, `/lp user <id> editor`, `/lp group <name> editor` and `/lp applyedits <code>` using official Request, bytebin sessions and Response application. Actual official-page editing/saving/application/readback and all three chat scopes have passed. Official trust and signed realtime application are supported: confirm the current browser with `/lp trusteditor xxxx-xxxx`, then page saves pass through the same controlled apply service and return a follow-up generation. Manual codes remain supported. The unrestricted official change handler is never invoked.

Build/install using the [Java bridge guide](./java-editor-bridge/README.md); place its JAR in Standalone `data/extensions`, restart, and configure `OBLP_EDITOR_BRIDGE_URL`, private `OBLP_EDITOR_BRIDGE_KEY` and `OBLP_EDITOR_TIMEOUT=30`. Both services need the same secret. Default bind is loopback8081; containers require explicit listen0.0.0.0 with host loopback mapping. Remote access needs TLS and network controls. Each profile only loads on its exact LuckPerms version; wrong profiles and unknown versions fail explicitly. Do not mix two official version JARs in the same build classpath.

Phase one edits existing user/group nodes only. New/deleted holders, tracks, changed meta/prefix/suffix and temporary/false structural nodes are rejected; unchanged special nodes remain. Sessions bind owner+bot and expire after15min. Manual requests reauthorize the current chat context; realtime has no new chat event and uses the fixed creation context while refreshing official permissions. Replay/scope/snapshot/protected-group changes are rejected. Links are echoed in the requesting chat, not guaranteed private messages. Partial/unknown outcomes never imply success or safe retries. External CLI/REST writes are outside the bridge lock: use a single-writer maintenance window, not a global transaction guarantee.

Public `/lp help` exposes usage only; `/lp whoami` shows the caller's account and `uuid:` identifier. Chinese feedback uses configurable message keys. Unsupported rename/clone and other operations are not reported successful.

## Migrate and verify

Back up old data, map identities, convert group memberships to `group.<name>` nodes, import into an isolated backend, and compare denial, wildcards, inheritance, contexts, expiry and revocation. Do not preserve old default management grants. Update consumers of removed local APIs before switching production.

```bash
pip install -e ".[test]"
python -m pytest tests -v
```

Protocol and adapter tests do not prove runtime parity with the official server. Optional integration tests require an isolated writable backend and explicit permission to write; skipped tests are not passes. Explicit official public-service HTTP 429/502/503/504 blocks produce a Python warning and a WARN/unverified integration result, never a PASSED test. Ordinary integration accepts the warning without replaying writes; publishing uses --require-complete and still requires all 28 cases. Assertions, permission failures, unknown write outcomes and cleanup failures remain errors.

Set `OBLP_INTEGRATION_URL`, privately set `OBLP_INTEGRATION_API_KEY`, and set `OBLP_INTEGRATION_ALLOW_WRITES=1`; then run `python -m pytest tests/test_official_integration.py -v`. The isolated profile requires an empty default group, default calculators and H2/SQL storage. Tests use and clean only random subjects/groups; do not point them at production.

测试结果以对应提交的 CI 作业为准；外部测试跳过不算通过。接口参考：[官方 OpenAPI](https://github.com/LuckPerms/rest-api/blob/main/src/main/resources/luckperms-openapi.yml)。

## 有界退避与共享冷却

只读 metadata/OCI GET 使用最多4次尝试、32次链请求、120秒内的有界退避，遵守 Retry-After。功能集成共享预算与冷却；未知上传、apply、trust 和权限写入不重放，压力测试仍遇429停止。当前不证明公共部署的POST429拒绝语义。

## License

MIT
