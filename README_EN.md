# nonebot-plugin-onebot-luckperms (OBLP)

Official LuckPerms REST integration for NoneBot2 and OneBot v11. Permission calculation and persistence belong to Standalone; Python only adapts platform identity, trusted contexts, permission hooks and supported chat operations.

> **0.2 is a breaking rewrite.** Local memory/SQLite/Redis permission stores, `get_store`, local `User/Group` evaluation, role default grants and the Python decision cache are removed. Existing data is not automatically read, deleted or migrated.
>
> See the [configuration example](<.env.example>) for initial administrators and service connections.

[中文文档](./README.md)

## Quick start

The default connection uses an existing official LuckPerms service.
See the [official REST guide](https://github.com/LuckPerms/rest-api) for backend deployment.

```bash
pip install nonebot-plugin-onebot-luckperms
```

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_onebot_luckperms"]
```

1. Open the [configuration example](<.env.example>).
2. Copy the required settings to your private environment file.
3. Replace the sample account IDs and service credentials.
4. Start NoneBot.

The example documents runtime environment variables, defaults and conditions.
It also covers initial administrators, the editor bridge and optional managed provisioning.

OneBot account IDs map to stable UUIDs. Private and group messages share one subject.
Use `/lp whoami` to inspect your own subject. Use the mapped UUID in the official console, not a QQ number.
Use HTTPS and authentication across networks. Failed startup health checks abort initialization.
Undefined permissions and check failures deny access. Authorization results are not cached and unknown writes are not replayed.
Configure cross-instance messaging according to the [official synchronization guide](https://github.com/LuckPerms/wiki/blob/master/pages/Syncing-data-between-servers.md).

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

Install a matching extension using the [Java bridge guide](<java-editor-bridge/README.md>). Connection settings and credential requirements are documented in the [configuration example](<.env.example>). Ordinary REST operations work without the editor bridge.

Phase one edits existing user/group nodes only. New/deleted holders, tracks, changed meta/prefix/suffix and temporary/false structural nodes are rejected; unchanged special nodes remain. Sessions bind owner+bot and expire after15min. Manual requests reauthorize the current chat context; realtime has no new chat event and uses the fixed creation context while refreshing official permissions. Replay/scope/snapshot/protected-group changes are rejected. Links are echoed in the requesting chat, not guaranteed private messages. Partial/unknown outcomes never imply success or safe retries. External CLI/REST writes are outside the bridge lock: use a single-writer maintenance window, not a global transaction guarantee.

Public `/lp help` exposes usage only; `/lp whoami` shows the caller's account and `uuid:` identifier. Chinese feedback uses configurable message keys. Unsupported rename/clone and other operations are not reported successful.

## Migrate and verify

Back up old data, map identities, convert group memberships to `group.<name>` nodes, import into an isolated backend, and compare denial, wildcards, inheritance, contexts, expiry and revocation. Do not preserve old default management grants. Update consumers of removed local APIs before switching production.

```bash
pip install -e ".[test]"
python -m pytest tests -v
```

Protocol and adapter tests do not prove runtime parity with the official server. Optional integration tests require an isolated writable backend and explicit permission to write; skipped tests are not passes. Explicit official public-service HTTP 429/502/503/504 blocks produce a Python warning and a WARN/unverified integration result, never a PASSED test. Ordinary integration accepts the warning without replaying writes; publishing uses --require-complete and still requires all 28 cases. Assertions, permission failures, unknown write outcomes and cleanup failures remain errors.

See the isolated-test section of the [configuration example](<.env.example>) for test variables and prerequisites. After preparing the isolated backend, run `python -m pytest tests/test_official_integration.py -v`.

Use the CI results for the exact tested commit. Skipped external tests are not passes. Reference: [official OpenAPI](https://github.com/LuckPerms/rest-api/blob/main/src/main/resources/luckperms-openapi.yml)。

## Retry and integration limits

Runtime download policy is documented in the [configuration example](<.env.example>). Read-only upstream probes have a separate 120-second window. Integration tests share a request budget and cooldown. Unknown upload, apply, trust and permission-write outcomes are not replayed. Stress tests stop on HTTP 429.

## Release recovery

The publishing workflow does not overwrite or delete an existing Release.
GitHub allows multiple drafts with the same tag; rerunning may create another draft.
The workflow verifies and publishes only the release ID bound to this invocation's creation output.
Preserve failed drafts and verify their original tag, asset hashes and acceptance results before a separate recovery.
If PyPI upload fails after publication, preserve the usable Release. Do not overwrite a version or move its tag blindly.

## License

MIT
