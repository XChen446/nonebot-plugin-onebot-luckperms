"""Thin command adapter for the pinned official LuckPerms REST contract.

No local permission resolution, entity persistence or editor protocol lives here.
Node selection is exact (context set equality), never effective-context matching.
"""
from __future__ import annotations

import json
import re
import shlex
import time
from uuid import UUID

from nonebot import on_command
from nonebot.adapters import Bot, Event
from nonebot.matcher import Matcher
from nonebot.params import CommandArg

from ..adapter import permission as permission_adapter
from ..adapter.identity import subject_for_user, subject_username
from ..backend.models import ContextSet, PermissionNode, QueryOptions
from ..backend.runtime import get_backend
from ..bootstrap import ENV_SUPERUSERS_GROUP
from ..message import msg, format_fault, report_fault
from ..faults import Fault, OperationResult
from ..backend.models import BackendError, BackendHTTPError
from dataclasses import dataclass, field, replace
import asyncio


def _record_delivery(manager, original, sent):
    try:
        manager.record_delivery(original, sent)
    except Exception:
        pass


@dataclass
class OperationTracker:
    phase: str = "initialize"
    write_attempted: bool = False
    completed_steps: list[str] = field(default_factory=list)
    result: OperationResult | None = None
    entity_read: bool = False

    def fail(self, exc):
        fault = exc.fault if isinstance(exc, BackendError) and isinstance(exc.fault, Fault) else Fault("identity" if self.phase == "identity" else "internal", self.phase, "command")
        if fault.phase == "read" or self.phase == "preread":
            fault = replace(fault, phase=self.phase)
        status = fault.status
        denied = isinstance(exc, BackendHTTPError) and status is not None and 400 <= status < 500 and status not in (408, 429)
        if not self.write_attempted:
            outcome = "not_started"
        elif denied:
            outcome = "partial" if any(s in {"remove", "add", "write"} for s in self.completed_steps) else "rejected"
        else:
            outcome = "unknown"
        self.result = OperationResult(outcome, self.write_attempted, tuple(self.completed_steps), fault)
        return self.result

    def uninitialized(self):
        self.result = OperationResult("not_started", False, fault=Fault("not_initialized", "initialize", "command"))
        return self.result

    def finish(self):
        if self.result is None:
            self.result = OperationResult("completed", self.write_attempted, tuple(self.completed_steps))
        return self.result


class _Feedback:
    def __init__(self):
        self.tracker = OperationTracker()
        self.messages = []
        self.deliveries = []

    def defer_delivery(self, manager, result):
        if isinstance(result, OperationResult):
            self.tracker.result = result
            self.deliveries.append((manager, result))

    async def send(self, text):
        self.messages.append(text)


def _tracker(matcher):
    tracker = getattr(matcher, "tracker", None)
    return tracker if isinstance(tracker, OperationTracker) else None


async def _run(matcher, phase, operation, *args, write=False, entity=False, **kwargs):
    tracker = _tracker(matcher)
    if tracker is not None:
        tracker.phase, tracker.entity_read = phase, entity
        if write:
            tracker.write_attempted = True
    try:
        value = await operation(*args, **kwargs)
    except asyncio.CancelledError:
        if tracker is not None:
            tracker.result = OperationResult("unknown" if tracker.write_attempted else "not_started", tracker.write_attempted, tuple(tracker.completed_steps))
        raise
    except Exception as exc:
        if tracker is not None:
            tracker.fail(exc)
        raise
    if tracker is not None:
        tracker.completed_steps.append(phase)
    return value


def _error_text(result, *, entity=False):
    fault = result.fault
    key = "target_not_found" if entity and not result.write_attempted and fault.category == "http" and fault.status == 404 else format_fault(fault, result)
    text = msg(key, usage="/lp help")
    if fault.phase == "preread" and not result.write_attempted:
        text += " 预读失败，未发送写请求。"
    return text


def _reserved_group(name):
    return isinstance(name, str) and name.lower() == ENV_SUPERUSERS_GROUP


def _guard_group(kind, subject):
    if kind == 'group' and _reserved_group(subject):
        raise CommandUsageError('内建环境名单组由启动配置管理，禁止手动修改')


def _guard_nodes(kind, subject, nodes):
    _guard_group(kind, subject)
    if any(n.key.lower() == 'group.' + ENV_SUPERUSERS_GROUP for n in nodes):
        raise CommandUsageError('禁止修改内建环境名单组继承；请修改 SUPERUSERS 后重启')

CLP = None
HELP = """官方 LuckPerms REST 管理命令：
/lp help（公开用法） | whoami（自己的账号与UUID）
/lp info | sync [user] | check <user> <node> [key=value ...]
/lp createuser <user> | deleteuser <user> | listusers
/lp creategroup <name> | deletegroup <name> | listgroups
/lp createtrack <name> | deletetrack <name> | listtracks
/lp user <user> create|delete|info|check <node> [context ...]
/lp user <user> promote|demote <track> [context ...]
/lp user <user> permission info|check|set|unset|settemp|unsettemp ...
/lp group <name> create|delete|info|listmembers
/lp group <name> permission info|check|set|unset|settemp|unsettemp ...
/lp user|group <id> parent info|add|remove|set|clear [context ...]
/lp group <name> setweight <integer> [context ...]
/lp group <name> setdisplayname <quoted name> [context ...]
/lp track <name> create|delete|info|set <groups...>|append <group>|remove <group>|clear
/lp tree <user|group> <id>：仅展示官方直接节点，不计算继承
permission set <node> [true|false] [context ...]
permission unset|unsettemp <node> [context ...]
permission settemp <node> <true|false> <positive duration: s/m/h/d> [context ...]
parent add|remove|set <group> [context ...]；clear [context ...]
user 为平台ID（默认 onebot_v11）、platform:<platform>:<id> 或 uuid:<uuid>。
相同key可多值context；删除仅匹配完全相同context；unset仅永久、unsettemp仅临时。
permission写仅权限/regex权限；不允许group/weight/displayname/meta/prefix/suffix保留前缀。
parent操作仅永久继承节点；set不影响临时节点。写操作非原子，失败不自动重试/回滚。
sync仅推送官方messaging更新，不代表本地重载；可能不支持。
编辑器（需官方Java桥）：/lp editor | user <id> editor | group <name> editor | applyedits <code>。
编辑器只编辑既有用户/组节点；实时连接需 /lp trusteditor <确认码>，手动应用码仍可使用。
不支持：rename/clone/primarygroup/meta/跨实体事务。"""


class CommandUsageError(ValueError):
    pass


def _need(args, minimum, usage, maximum=None):
    if len(args) < minimum or (maximum is not None and len(args) > maximum):
        raise CommandUsageError(usage)


def _name(value):
    if _reserved_group(value):
        return ENV_SUPERUSERS_GROUP
    if not re.fullmatch(r"[a-z0-9]{1,36}", value):
        raise CommandUsageError("聊天命令组/track名称须为1至36位小写英文字母或数字")
    return value


def _subject(value):
    if value.startswith("uuid:"):
        try:
            return str(UUID(value[5:]))
        except ValueError:
            raise CommandUsageError("uuid:<uuid> 格式错误") from None
    if value.startswith("platform:"):
        parts = value.split(":", 2)
        if len(parts) != 3 or not parts[1] or not parts[2]:
            raise CommandUsageError("使用 platform:<platform>:<id>")
        return str(subject_for_user(parts[2], platform=parts[1]))
    if not value:
        raise CommandUsageError("用户ID不能为空")
    return str(subject_for_user(value))


def _parse_context(args):
    pairs = []
    for item in args:
        if "=" not in item:
            raise CommandUsageError("上下文必须为 key=value，不接受未识别参数")
        key, value = item.split("=", 1)
        if not key or not value:
            raise CommandUsageError("上下文key/value不能为空")
        pairs.append({"key": key, "value": value})
    return ContextSet.from_pairs(pairs)


def _context_key(context):
    return frozenset((p["key"], p["value"]) for p in context.to_pairs())


def _parse_duration(value):
    match = re.fullmatch(r"([0-9]+)([smhd]?)", value.lower())
    if not match or int(match[1]) <= 0:
        raise CommandUsageError("时长必须为正整数，可用 s/m/h/d 后缀")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def _permission_key(key):
    # Official special-node parsers use case-insensitive markers. This is an
    # authorization boundary, not a permission evaluator: conservatively reject
    # all reserved categories even when their remainder is malformed.
    reserved = ("group.", "weight.", "displayname.", "meta.", "prefix.", "suffix.")
    if key.lower().startswith(reserved):
        raise CommandUsageError("permission操作不能管理继承/weight/display/meta/prefix/suffix节点；使用对应授权命令")
    if key.startswith(("r=", "R=")) and len(key) <= 2:
        raise CommandUsageError("regex权限pattern不能为空")
    return key


def _bool(value):
    if value.lower() not in ("true", "false"):
        raise CommandUsageError("权限值必须为 true 或 false")
    return value.lower() == "true"


def _dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


async def _check_lp(bot, event, matcher, node_key):
    # One call to the central fail-closed adapter. No SUPERUSER or wildcard fallback.
    diagnostic = None
    try:
        allowed = await permission_adapter.check_permission(bot, event, node_key)
        diagnostic = permission_adapter.get_check_result()
    except Exception:
        from ..faults import CheckResult
        allowed = False
        diagnostic = CheckResult(False, {}, Fault("internal", "permission_check", "adapter"))
    if not allowed:
        fault = diagnostic.fault if diagnostic is not None else None
        tracker = _tracker(matcher)
        fault = fault or Fault("authorization", "permission_check", "command")
        result = OperationResult("not_started" if diagnostic is not None and diagnostic.fault is not None else "rejected", False, fault=fault)
        if tracker is not None:
            tracker.result = result
        await matcher.send(_error_text(result))
    return bool(allowed)


def register_admin_commands():
    global CLP
    if CLP is None:
        CLP = on_command("lp", aliases={"luckperms"}, block=True)
        CLP.handle()(_handler)


async def _handler(bot: Bot, event: Event, matcher: Matcher, arg=CommandArg()):
    feedback = _Feedback()
    tracker = feedback.tracker
    try:
        parts = shlex.split(arg.extract_plain_text().strip()) or ["help"]
        await _dispatch(bot, event, feedback, parts)
    except asyncio.CancelledError:
        raise
    except CommandUsageError as exc:
        if tracker.result is not None:
            feedback.messages.append(_error_text(tracker.result, entity=tracker.entity_read))
        else:
            tracker.result = OperationResult("not_started", False, fault=Fault("arguments", "initialize", "command"))
            feedback.messages.append(str(exc))
    except ValueError:
        if tracker.result is None and any(s in {"write", "add", "remove"} for s in tracker.completed_steps):
            fault = Fault("internal", "message_load", "command")
            tracker.result = OperationResult("completed", tracker.write_attempted, tuple(tracker.completed_steps), secondary=(fault,))
            report_fault(fault, tracker.result)
            feedback.messages.append(msg("operation_completed"))
        else:
            if tracker.result is None:
                tracker.result = OperationResult("not_started", False, fault=Fault("arguments", "initialize", "command"))
            feedback.messages.append(_error_text(tracker.result))
    except Exception as exc:
        if tracker.result is None and any(s in {"write", "add", "remove"} for s in tracker.completed_steps):
            fault = Fault("internal", "message_load", "command")
            tracker.result = OperationResult("completed", tracker.write_attempted, tuple(tracker.completed_steps), secondary=(fault,))
            report_fault(fault, tracker.result)
            feedback.messages.append(msg("operation_completed"))
        else:
            result = tracker.result or tracker.fail(exc)
            feedback.messages.append(_error_text(result, entity=tracker.entity_read))
    result = tracker.finish()
    if result.fault is not None:
        report_fault(result.fault, result)
    for text in feedback.messages:
        try:
            await matcher.send(text)
        except asyncio.CancelledError:
            result = replace(result, delivery="failed", secondary=(*result.secondary, Fault("unavailable", "send", "command")))
            tracker.result = result
            report_fault(result.secondary[-1], result)
            for manager, original in feedback.deliveries:
                _record_delivery(manager, original, False)
            raise
        except Exception:
            result = replace(result, delivery="failed", secondary=(*result.secondary, Fault("internal", "send", "command")))
            tracker.result = result
            report_fault(result.secondary[-1], result)
            for manager, original in feedback.deliveries:
                _record_delivery(manager, original, False)
            return result
    for manager, original in feedback.deliveries:
        _record_delivery(manager, original, True)
    return replace(result, delivery="sent")


async def _dispatch(bot, event, matcher, parts):
    cmd = parts[0].lower()
    args = parts[1:]
    if cmd in {'editor', 'apply', 'applyedits', 'trusteditor'}:
        from ..editor.sessions import get_editor_manager
        from .editor import handle_editor, handle_apply, handle_trust
        manager = get_editor_manager()
        if manager is None:
            await matcher.send('编辑器桥未配置或不可用；请管理员安装官方Java编辑扩展并配置 OBLP_EDITOR_BRIDGE_URL/KEY')
            return
        if cmd == 'editor':
            _need(args, 0, 'editor 不接受额外参数', 0)
            await handle_editor(bot, event, matcher, manager, {'type': 'global'})
        elif cmd == 'trusteditor':
            _need(args, 1, 'trusteditor <信任确认码>', 1)
            await handle_trust(bot, event, matcher, manager, args[0])
        else:
            _need(args, 1, 'applyedits <应用码>', 1)
            await handle_apply(bot, event, matcher, manager, args[0])
        return
    if cmd in {"rename", "clone", "bootstrap"}:
        await matcher.send("不支持此操作：固定官方REST无安全契约；bootstrap须独立部署处理")
        return
    if cmd in {'whoami', 'identity'}:
        from ..adapter.identity import get_resolver, subject_uuid
        resolver = get_resolver()
        if resolver is None:
            tracker = _tracker(matcher)
            if tracker is not None:
                tracker.uninitialized()
            await matcher.send('身份解析器未初始化，请联系管理员')
            return
        async def resolve_identity():
            identity = await resolver.resolve(bot, event)
            subject = subject_uuid(identity)
            if identity.role not in {"member", "admin", "owner"}:
                raise ValueError("invalid identity role")
            return identity, subject
        identity, subject = await _run(matcher, "identity", resolve_identity)
        await matcher.send(f'当前平台：{identity.platform}\n你的账号：{identity.user_id}\n权限主体：uuid:{subject}\n当前角色：{identity.role}')
        return
    if cmd in {"help", "?"}:
        # Public usage contains no holder data; access checks happen per operation.
        await matcher.send(HELP)
        return
    aliases = {
        "createuser": ("user", "create"), "deleteuser": ("user", "delete"),
        "creategroup": ("group", "create"), "deletegroup": ("group", "delete"),
        "createtrack": ("track", "create"), "deletetrack": ("track", "delete"),
    }
    if cmd in aliases:
        _need(args, 1, "此命令需要一个目标", 1)
        kind, action = aliases[cmd]
        return await _dispatch(bot, event, matcher, [kind, args[0], action])
    if cmd in {"user", "group", "track"}:
        _need(args, 2, "使用 /lp user|group|track <id> <action>")
        action = args[1].lower()
        tail = args[2:]
        if action == 'editor' and cmd in {'user', 'group'}:
            _need(tail, 0, 'editor 不接受额外参数', 0)
            from ..editor.sessions import get_editor_manager
            from .editor import handle_editor
            manager = get_editor_manager()
            if manager is None:
                await matcher.send('编辑器桥未配置或不可用；请管理员配置 OBLP_EDITOR_BRIDGE_URL/KEY')
                return
            target = _subject(args[0]) if cmd == 'user' else _name(args[0])
            if cmd == 'group' and _reserved_group(target):
                raise CommandUsageError('内建环境名单组不允许编辑')
            await handle_editor(bot, event, matcher, manager, {'type': cmd, 'id': target})
            return
        supported = {"create", "delete", "info"}
        if cmd == "track":
            supported |= {"set", "append", "remove", "clear"}
        else:
            supported |= {"permission", "parent", "check"}
            if cmd == "user":
                supported |= {"promote", "demote"}
            else:
                supported |= {"setweight", "setdisplayname", "listmembers"}
        if action not in supported:
            await matcher.send("不支持此操作：固定官方REST无安全契约；使用 /lp help")
            return
        suffix = action
        if action in {"permission", "parent"}:
            _need(tail, 1, "需要节点子操作；使用 /lp help")
            sub = tail[0].lower()
            valid = {"info", "set", "unset", "settemp", "unsettemp", "check"} if action == "permission" else {"info", "add", "remove", "set", "clear"}
            if sub not in valid:
                await matcher.send("不支持此节点子操作；使用 /lp help")
                return
            suffix += "." + sub
        if not await _check_lp(bot, event, matcher, f"luckperms.{cmd}.{suffix}"):
            return
        client = get_backend()
        if client is None:
            tracker = _tracker(matcher)
            if tracker is not None:
                tracker.uninitialized()
            await matcher.send("官方后端未初始化")
            return
        entity_id = _subject(args[0]) if cmd == "user" else _name(args[0])
        if cmd == 'group' and action not in {'info', 'check', 'listmembers'} and not (action in {'permission', 'parent'} and tail[0].lower() in {'info', 'check'}):
            _guard_group(cmd, entity_id)
        if cmd == "track":
            await _cmd_track(matcher, client, entity_id, [action, *tail])
        else:
            await _cmd_entity(matcher, client, cmd, entity_id, action, tail)
        return
    list_kinds = {"listusers": "user", "listgroups": "group", "listtracks": "track"}
    if cmd in list_kinds:
        node = f"luckperms.{list_kinds[cmd]}.list"
    elif cmd in {"info", "sync", "check", "tree"}:
        node = f"luckperms.{cmd}"
    else:
        if await _check_lp(bot, event, matcher, "luckperms.help"):
            await matcher.send("未知命令；使用 /lp help")
        return
    if not await _check_lp(bot, event, matcher, node):
        return
    client = get_backend()
    if client is None:
        tracker = _tracker(matcher)
        if tracker is not None:
            tracker.uninitialized()
        await matcher.send("官方后端未初始化")
        return
    if cmd in list_kinds:
        _need(args, 0, "list不接受参数", 0)
        method = {"user": client.list_users, "group": client.list_groups, "track": client.list_tracks}[list_kinds[cmd]]
        await matcher.send(_dump(await _run(matcher, "read", method)))
    elif cmd == "info":
        _need(args, 0, "info不接受参数", 0)
        await matcher.send("官方REST health:\n" + _dump(await _run(matcher, "health", client.health)))
    elif cmd == "sync":
        _need(args, 0, "sync [user]", 1)
        await _run(matcher, "write", client.push_update, _subject(args[0]) if args else None, write=True)
        await matcher.send("官方messaging更新已接受；不代表同步完成或本地重载")
    elif cmd == "check":
        _need(args, 2, "check <user> <node> [context ...]")
        await _cmd_check(matcher, client, _subject(args[0]), args[1], args[2:])
    elif cmd == "tree":
        _need(args, 2, "tree <user|group> <id>", 2)
        if args[0] not in {"user", "group"}:
            raise CommandUsageError("tree <user|group> <id>")
        target = _subject(args[1]) if args[0] == "user" else _name(args[1])
        nodes = await _run(matcher, "read", client.get_nodes, args[0], target, entity=True)
        await matcher.send("仅官方直接节点（不解析继承树）:\n" + _dump([n.to_payload() for n in nodes]))


async def _cmd_entity(matcher, client, kind, entity_id, action, args):
    if action not in {'info', 'check', 'listmembers', 'permission', 'parent'}:
        _guard_group(kind, entity_id)
    if kind == 'user' and action in {'delete', 'promote', 'demote'}:
        current_nodes = await _run(matcher, "preread", client.get_nodes, "user", entity_id, entity=True)
        _guard_nodes(kind, entity_id, current_nodes)
    if action == "permission":
        return await _cmd_permission(matcher, client, entity_id, kind == "user", args)
    if action == "parent":
        return await _cmd_parent(matcher, client, entity_id, kind == "user", args)
    if action == "check":
        _need(args, 1, "check <node> [context ...]")
        return await _cmd_check(matcher, client, entity_id, args[0], args[1:], kind=kind)
    if action in {"create", "delete", "info"}:
        _need(args, 0, f"{action}不接受额外参数", 0)
        if action == "create":
            if kind == "user":
                result = await _run(matcher, "write", client.create_user, entity_id, subject_username(entity_id), write=True)
            else:
                result = await _run(matcher, "write", client.create_group, entity_id, write=True)
            await matcher.send("官方创建结果:\n" + _dump(result))
        elif action == "delete":
            await _run(matcher, "write", getattr(client, f"delete_{kind}"), entity_id, write=True)
            await matcher.send("官方删除请求完成；不承诺跨实体级联清理")
        else:
            await matcher.send(_dump(await _run(matcher, "read", getattr(client, f"get_{kind}"), entity_id, entity=True)))
    elif action in {"promote", "demote"}:
        _need(args, 1, f"{action} <track> [context ...]")
        track_name = _name(args[0])
        track = await _run(matcher, "preread", client.get_track, track_name, entity=True)
        if any(_reserved_group(group) for group in track['groups']):
            raise CommandUsageError('禁止通过轨道修改内建环境名单组继承')
        result = await _run(matcher, "write", getattr(client, action), entity_id, track_name, _parse_context(args[1:]), write=True)
        tracker = _tracker(matcher)
        if tracker is not None:
            status = result["status"]
            successes = {"success", "added_to_first_group"} if action == "promote" else {"success", "removed_from_first_group"}
            no_change = "end_of_track" if action == "promote" else "not_on_track"
            steps = tuple(tracker.completed_steps)
            unconfirmed = tuple(s for s in steps if s != "write")
            if result["success"] is not (status in successes):
                tracker.result = OperationResult("unknown", True, unconfirmed, Fault("protocol", "write", "command"))
            elif status in successes or status == no_change:
                tracker.result = OperationResult("completed", True, steps)
            elif status in {"malformed_track", "ambiguous_call"}:
                tracker.result = OperationResult("rejected", True, unconfirmed)
            else:
                tracker.result = OperationResult("unknown", True, unconfirmed, Fault("internal", "write", "command"))
        await matcher.send("官方track结果:\n" + _dump(result))
    elif action == "listmembers":
        _need(args, 0, "listmembers不接受额外参数", 0)
        await matcher.send("官方继承节点搜索（不是有效成员推导）:\n" + _dump(await _run(matcher, "read", client.search_users, group=entity_id)))
    elif action in {"setweight", "setdisplayname"}:
        _need(args, 1, f"{action} <value> [context ...]")
        context = _parse_context(args[1:])
        prefix = "weight." if action == "setweight" else "displayname."
        if action == "setweight":
            try:
                weight = int(args[0])
                if not -2147483648 <= weight <= 2147483647:
                    raise ValueError
                value = str(weight)
            except ValueError:
                raise CommandUsageError("weight必须为32位有符号整数") from None
        else:
            value = args[0]
        nodes = await _run(matcher, "preread", client.get_nodes, kind, entity_id, entity=True)
        old = [n for n in nodes if n.type == ("weight" if action == "setweight" else "display_name") and n.key.lower().startswith(prefix) and n.expiry is None and _context_key(n.contexts) == _context_key(context)]
        await _replace_selected(matcher, client, kind, entity_id, old, PermissionNode(key=prefix + value, contexts=context))


async def _remove_selected(matcher, client, kind, entity_id, selected):
    _guard_nodes(kind, entity_id, selected)
    if not selected:
        await matcher.send("无匹配节点，未发送写请求")
        return
    await _run(matcher, "remove", client.remove_nodes, kind, entity_id, selected, write=True)
    await matcher.send(f"官方精确删除请求完成（{len(selected)}节点；非原子bulk，不承诺事务）")


async def _replace_selected(matcher, client, kind, entity_id, selected, new_node):
    _guard_nodes(kind, entity_id, [*selected, new_node])
    # No full PUT: unrelated contexts/nodes and concurrent additions must survive.
    if selected:
        try:
            await _run(matcher, "remove", client.remove_nodes, kind, entity_id, selected, write=True)
        except Exception as exc:
            tracker = _tracker(matcher) or OperationTracker(phase="remove", write_attempted=True)
            result = tracker.result or tracker.fail(exc)
            await matcher.send("非原子替换：删除失败，未尝试添加；" + _error_text(result))
            return
    try:
        await _run(matcher, "add", client.add_nodes, kind, entity_id, [new_node], merge_strategy="none", write=True)
    except Exception as exc:
        tracker = _tracker(matcher) or OperationTracker(phase="add", write_attempted=True, completed_steps=["remove"] if selected else [])
        result = tracker.result or tracker.fail(exc)
        await matcher.send("非原子替换：新节点添加未确认完成；未回滚；" + _error_text(result))
        return
    await matcher.send("官方节点写请求完成；读取/删除/添加非原子，未承诺事务")


async def _cmd_permission(matcher, client, entity_id, is_user, args):
    kind = "user" if is_user else "group"
    _need(args, 1, "permission info|check|set|unset|settemp|unsettemp")
    action = args[0].lower()
    tail = args[1:]
    if action == "check":
        _need(tail, 1, "permission check <node> [context ...]")
        return await _cmd_check(matcher, client, entity_id, tail[0], tail[1:], kind=kind)
    if action == "info":
        _need(tail, 0, "permission info不接受参数", 0)
        nodes = await _run(matcher, "read", client.get_nodes, kind, entity_id, entity=True)
        await matcher.send(_dump([n.to_payload() for n in nodes]))
        return
    if action not in {"set", "unset", "settemp", "unsettemp"}:
        raise CommandUsageError("不支持此permission操作")
    _need(tail, 1, "需要节点key；使用 /lp help")
    _guard_group(kind, entity_id)
    key = _permission_key(tail[0])
    temporary = action in {"settemp", "unsettemp"}
    expiry = None
    value = True
    offset = 1
    if action == "settemp":
        _need(tail, 3, "settemp <node> <true|false> <duration> [context ...]")
        value = _bool(tail[1])
        expiry = int(time.time()) + _parse_duration(tail[2])
        offset = 3
    elif action == "set" and len(tail) > 1 and "=" not in tail[1]:
        value = _bool(tail[1])
        offset = 2
    context = _parse_context(tail[offset:])
    nodes = await _run(matcher, "preread", client.get_nodes, kind, entity_id, entity=True)
    selected = [n for n in nodes if n.type in {"permission", "regex_permission"} and n.key == key and (n.expiry is not None) == temporary and _context_key(n.contexts) == _context_key(context)]
    if action in {"unset", "unsettemp"}:
        return await _remove_selected(matcher, client, kind, entity_id, selected)
    await _replace_selected(matcher, client, kind, entity_id, selected, PermissionNode(key=key, value=value, expiry=expiry, contexts=context))


async def _cmd_parent(matcher, client, entity_id, is_user, args):
    kind = "user" if is_user else "group"
    _need(args, 1, "parent info|add|remove|set|clear")
    action = args[0].lower()
    tail = args[1:]
    if action == "info":
        _need(tail, 0, "parent info不接受参数", 0)
        nodes = await _run(matcher, "read", client.get_nodes, kind, entity_id, entity=True)
        await matcher.send(_dump([n.to_payload() for n in nodes if n.key.startswith("group.")]))
        return
    if action not in {"add", "remove", "set", "clear"}:
        raise CommandUsageError("不支持此parent操作")
    if action != "clear":
        _need(tail, 1, "parent add|remove|set <group> [context ...]")
        if _reserved_group(tail[0]):
            raise CommandUsageError('禁止手动修改内建环境名单组继承或轨道')
        group = _name(tail[0])
        context = _parse_context(tail[1:])
    else:
        group = None
        context = _parse_context(tail)
    _guard_group(kind, entity_id)
    nodes = await _run(matcher, "preread", client.get_nodes, kind, entity_id, entity=True)
    selected = [n for n in nodes if n.type == "inheritance" and n.key.startswith("group.") and n.expiry is None and _context_key(n.contexts) == _context_key(context) and (action in {"clear", "set"} or n.key == "group." + group)]
    if action in {"clear", "remove"}:
        return await _remove_selected(matcher, client, kind, entity_id, selected)
    _guard_nodes(kind, entity_id, selected)
    await _run(matcher, "preread", client.get_group, group, entity=True)
    new_node = PermissionNode(key="group." + group, contexts=context)
    if action == "add":
        await _run(matcher, "add", client.add_nodes, kind, entity_id, [new_node], merge_strategy="none", write=True)
        await matcher.send("官方永久继承节点添加请求完成（非原子）")
    else:
        await _replace_selected(matcher, client, kind, entity_id, selected, new_node)


async def _cmd_check(matcher, client, entity_id, node_key, ctx_args, *, kind="user"):
    options = QueryOptions(contexts=_parse_context(ctx_args))
    decision = await _run(matcher, "permission_check", client.check, entity_id, node_key, options, kind=kind)
    await matcher.send(f"官方结果: {decision.result}\n命中节点: " + _dump(decision.node.to_payload() if decision.node else None))


async def _cmd_track(matcher, client, name, args):
    action, tail = args[0], args[1:]
    if action in {"create", "delete", "info", "clear"}:
        _need(tail, 0, f"track {action}不接受额外参数", 0)
    if action == "create":
        await matcher.send("官方创建结果:\n" + _dump(await _run(matcher, "write", client.create_track, name, write=True)))
    elif action == "delete":
        await _run(matcher, "write", client.delete_track, name, write=True)
        await matcher.send("官方track删除请求完成")
    elif action == "info":
        await matcher.send(_dump(await _run(matcher, "read", client.get_track, name, entity=True)))
    else:
        if action == "set":
            groups = [_name(g) for g in tail]
            if len(set(groups)) != len(groups):
                raise CommandUsageError("track groups不能重复")
        elif action == "clear":
            groups = []
        elif action in {"append", "remove"}:
            _need(tail, 1, f"track {action} <group>", 1)
            if _reserved_group(tail[0]):
                raise CommandUsageError('禁止手动修改内建环境名单组继承或轨道')
            group = _name(tail[0])
            current = await _run(matcher, "preread", client.get_track, name, entity=True)
            groups = list(current["groups"])
            if action == "append":
                if group in groups:
                    await matcher.send("组已在track中，未写入")
                    return
                groups.append(group)
            else:
                if group not in groups:
                    await matcher.send("track无匹配组，未写入")
                    return
                groups.remove(group)
        else:
            raise CommandUsageError("不支持此track操作")
        if any(_reserved_group(group) for group in groups):
            raise CommandUsageError('轨道不得包含内建环境名单组')
        for group in groups:
            await _run(matcher, "preread", client.get_group, group, entity=True)
        await _run(matcher, "write", client.update_track, name, groups, write=True)
        await matcher.send("官方track groups更新请求完成；读取/更新非原子，可能存在并发覆盖")
