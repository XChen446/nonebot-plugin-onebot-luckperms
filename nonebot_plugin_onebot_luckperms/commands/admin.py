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
from ..adapter.identity import (IDENTITY_META_KEYS, identity_nodes, read_identity,
                               subject_for_user, subject_username)
from ..backend.models import ActionQuery, ContextSet, PermissionNode, QueryOptions, SearchQuery
from ..backend.runtime import get_backend
from ..bootstrap import ENV_SUPERUSERS_GROUP
from ..core.holders import find_node_holders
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
        text += "（预读失败，未发送写请求。）"
    return text


def _reserved_group(name):
    return isinstance(name, str) and name.lower() == ENV_SUPERUSERS_GROUP


def _guard_group(kind, subject):
    if kind == 'group' and _reserved_group(subject):
        raise CommandUsageError('内建环境名单组由启动配置管理，不能手动修改。')


def _guard_nodes(kind, subject, nodes):
    _guard_group(kind, subject)
    if any(n.key.lower() == 'group.' + ENV_SUPERUSERS_GROUP for n in nodes):
        raise CommandUsageError('不能修改内建环境名单组的继承。请改 SUPERUSERS 后重启。')

CLP = None
HELP = """官方 LuckPerms 管理命令。权限由官方服务计算，这里只做转发。

查自己
  /lp whoami          你的账号、权限主体和当前角色
  /lp info            后端健康状况

查权限
  /lp check <用户> <节点> [上下文 ...]
  /lp find <节点>     谁直接挂着这个节点（含一级组成员，不展开多级继承）
  /lp user <用户> permission info|check <节点> [上下文 ...]
  /lp group <组名> permission info|check <节点> [上下文 ...]

授权
  用户和组各有一套，写法相同。
  把 user <用户> 换成 group <组名> 即可。
  permission set <节点> [true|false] [上下文 ...]
  permission unset <节点> [上下文 ...]
  permission settemp <节点> <true|false> <时长> [上下文 ...]
  permission unsettemp <节点> [上下文 ...]

继承：子级写组名，等价于原版的 group.<组名> 节点
  /lp user <用户> parent add|remove <组名> [上下文 ...]
  /lp user <用户> parent info|clear [上下文 ...]

元数据：与官方 meta 命令一一对应，prefix/suffix 的键里带优先级
  /lp user <用户> meta info | clear
  /lp user <用户> meta set|unset <键> [值] [上下文 ...]
  /lp user <用户> meta settemp <键> <值> <时长> [上下文 ...]
  /lp user <用户> meta unsettemp <键> [上下文 ...]
  /lp user <用户> meta addprefix|addsuffix <文本> [上下文 ...]
  /lp user <用户> meta setprefix|setsuffix <优先级> <文本> [上下文 ...]
  /lp user <用户> meta removeprefix|removesuffix <优先级> [上下文 ...]
  以及对应的 addtemp|settemp|removetemp prefix|suffix

其它
  /lp createuser|deleteuser|creategroup|deletegroup|createtrack|deletetrack <名字>
  /lp listusers|listgroups|listtracks
  /lp user <用户> promote|demote <轨道> [上下文 ...]
  /lp user <用户> identity info|set [昵称]  查看或补写平台账号；昵称可省略，默认写账号本身
  /lp group <组名> setweight <整数> | setdisplayname <加引号的名称> | listmembers
  /lp track <轨道> set|append|remove|clear ...
  /lp tree <user|group> <名字>    只看官方直接节点，不展开继承
  /lp log [page <页码>|user|group|track|search <值>]  官方操作日志
  /lp sync [user]                 通知官方推送变更，不代表本地重载

编辑器（需要官方 Java 编辑扩展）
  /lp editor | /lp user <用户> editor | /lp group <组名> editor
  /lp applyedits <应用码> | /lp trusteditor <确认码>

用户标识
  可以是裸平台 ID（默认 onebot_v11）、platform:<平台>:<id> 或 uuid:<UUID>。
  同一个 key 可以带多个上下文值。
  删除时只匹配完全相同的上下文。

节点类别
  unset 只删永久节点。unsettemp 只删临时节点。两者不能互相替代。
  permission 只写权限和 regex 权限节点。
  permission 不能改 group/weight/displayname/meta/prefix/suffix。

继承节点
  parent 只写永久继承节点。set 不改动临时节点。

写入行为
  写操作非原子。先删后加不是事务。
  失败后不自动重试或回滚。
  不支持：rename、clone、primarygroup、meta/prefix/suffix 编辑、跨实体事务。
  授权节点只在业务插件用 require() 检查时，才限制对应功能。"""


class CommandUsageError(ValueError):
    pass


def _need(args, minimum, usage, maximum=None):
    if len(args) < minimum or (maximum is not None and len(args) > maximum):
        raise CommandUsageError(usage)


def _name(value):
    if _reserved_group(value):
        return ENV_SUPERUSERS_GROUP
    # Same rule the backend accepts. Official group names may contain underscores
    # (this plugin's own reserved group does), so rejecting them here would block
    # holders LuckPerms already stores.
    if (not value or len(value) > 36 or any(character.isspace() for character in value)
            or value in (".", "..") or "/" in value or "\\" in value):
        raise CommandUsageError("组/track名称须为1至36位、不含空白或斜杠")
    return value


def _username(value):
    """Official username: at most 16 characters, no control characters.

    A nickname is free text chosen by the person being managed, so it is cleaned
    rather than trusted: control characters would corrupt every line it appears
    on, and surrounding whitespace is not part of a name.
    """
    if not isinstance(value, str):
        raise CommandUsageError("昵称必须是字符串")
    cleaned = "".join(c for c in value if ord(c) >= 32 and ord(c) != 127).strip()
    if not cleaned:
        raise CommandUsageError("昵称清洗后为空，无法写入 username")
    return cleaned[:16]


def _meta_segment(value, label, limit=64):
    """One dot-free segment: meta keys and values are joined by dots in the node key."""
    if not isinstance(value, str) or not value or "." in value:
        raise CommandUsageError(f"{label}须为非空且不含点号的字符串")
    if any(ord(c) < 32 or ord(c) == 127 for c in value) or len(value) > limit:
        raise CommandUsageError(f"{label}含控制字符或超过 {limit} 字符")
    return value


def _meta_text(value, limit=256):
    """Prefix/suffix text: free text, but never a line break or a control character."""
    if not isinstance(value, str) or not value.strip():
        raise CommandUsageError("文本不能为空")
    cleaned = "".join(c for c in value if ord(c) >= 32 and ord(c) != 127)
    if len(cleaned) > limit:
        raise CommandUsageError(f"文本不能超过 {limit} 字符")
    return cleaned


def _meta_priority(value):
    if not isinstance(value, str) or not value.isdigit() or int(value) > 2147483647:
        raise CommandUsageError("优先级须为 0 到 2147483647 的整数")
    return int(value)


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
            raise CommandUsageError("上下文必须写成 key=value，每一个键都要能识别。")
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
    # Official special-node parsers use case-insensitive markers. Weight,
    # displayname, inheritance and meta have their own commands now, so routing
    # them through permission set would create a node the official evaluator
    # never treats as a permission.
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


_registered_subjects: set[str] = set()


async def _register_sender(bot, event):
    """Record the sender's account the first time they actually use the plugin.

    Registration is lazy on purpose: a message hook would write a user for every
    passer-by, while a user who runs a command has already shown they exist here.
    One process keeps the set, so a restart costs at most one read per active user.
    """
    client = get_backend()
    if client is None:
        return
    try:
        from ..adapter.identity import get_resolver, subject_uuid
        resolver = get_resolver()
        if resolver is None:
            return
        identity = await resolver.resolve(bot, event)
        subject = subject_uuid(identity)
    except Exception:
        return
    if subject in _registered_subjects:
        return
    try:
        # No read: both writes are idempotent (create-or-update, set semantics), so
        # registering costs one write pair per subject per process and never
        # disturbs the command's own read path.
        nickname = getattr(getattr(event, "sender", None), "nickname", None)
        label = _username(nickname) if isinstance(nickname, str) and nickname.strip() else _username(identity.user_id)
        await client.create_user(subject, label)
        await client.add_nodes("user", subject,
                               list(identity_nodes(identity.user_id, identity.platform)))
    except Exception as exc:
        # A best-effort bookkeeping write must never fail the command that caused
        # it; the fault is still recorded so it is not silent.
        report_fault(Fault("unavailable", "identity", "command"), OperationResult("unknown", True))
        return
    _registered_subjects.add(subject)


async def _handler(bot: Bot, event: Event, matcher: Matcher, arg=CommandArg()):
    feedback = _Feedback()
    tracker = feedback.tracker
    try:
        parts = shlex.split(arg.extract_plain_text().strip()) or ["help"]
        if parts[0].lower() not in {"help", "?"}:
            await _register_sender(bot, event)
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
            await matcher.send('编辑桥不可用。请管理员安装官方 Java 编辑扩展，并配置 OBLP_EDITOR_BRIDGE_URL 和 OBLP_EDITOR_BRIDGE_KEY。')
            return
        if cmd == 'editor':
            _need(args, 0, 'editor', 0)
            await handle_editor(bot, event, matcher, manager, {'type': 'global'})
        elif cmd == 'trusteditor':
            _need(args, 1, 'trusteditor <信任确认码>', 1)
            await handle_trust(bot, event, matcher, manager, args[0])
        else:
            tail = list(args)
            force = bool(tail) and tail[-1].lower() in {"--force", "-f"}
            if force:
                tail.pop()
            _need(tail, 1, 'applyedits <应用码> [--force]', 1)
            await handle_apply(bot, event, matcher, manager, tail[0], force=force)
        return
    if cmd in {"rename", "clone", "bootstrap"}:
        await matcher.send("这个操作需要单独部署处理：官方 REST 没有对应的安全契约。用 /lp help 查看可用命令。")
        return
    if cmd in {'whoami', 'identity'}:
        from ..adapter.identity import get_resolver, subject_uuid
        resolver = get_resolver()
        if resolver is None:
            tracker = _tracker(matcher)
            if tracker is not None:
                tracker.uninitialized()
            await matcher.send('身份解析器还没有初始化，请联系管理员。')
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
        _need(args, 2, "user|group|track <标识> <操作>")
        action = args[1].lower()
        tail = args[2:]
        if action == 'editor' and cmd in {'user', 'group'}:
            _need(tail, 0, 'editor', 0)
            from ..editor.sessions import get_editor_manager
            from .editor import handle_editor
            manager = get_editor_manager()
            if manager is None:
                await matcher.send('编辑桥不可用。请管理员配置 OBLP_EDITOR_BRIDGE_URL 和 OBLP_EDITOR_BRIDGE_KEY。')
                return
            target = _subject(args[0]) if cmd == 'user' else _name(args[0])
            if cmd == 'group' and _reserved_group(target):
                raise CommandUsageError('内建环境名单组不允许编辑。')
            await handle_editor(bot, event, matcher, manager, {'type': cmd, 'id': target})
            return
        supported = {"create", "delete", "info"}
        if cmd == "track":
            supported |= {"set", "append", "remove", "clear"}
        else:
            supported |= {"permission", "parent", "check", "meta"}
            if cmd == "user":
                supported |= {"promote", "demote", "identity"}
            else:
                supported |= {"setweight", "setdisplayname", "listmembers"}
        if action not in supported:
            await matcher.send("这个操作需要单独部署处理：官方 REST 没有对应的安全契约。用 /lp help 查看可用命令。")
            return
        suffix = action
        if action in {"permission", "parent", "meta"}:
            _need(tail, 1, "这里还需要一个子操作（如 info、set）。用 /lp help 查看用法")
            sub = tail[0].lower()
            valid = {"info", "set", "unset", "settemp", "unsettemp", "check"} if action == "permission" else {"info", "add", "remove", "set", "clear"}
            if action == "meta":
                valid = set(META_ACTIONS)
            if sub not in valid:
                await matcher.send("不支持这个子操作。用 /lp help 查看用法。")
                return
            suffix += "." + sub
        if not await _check_lp(bot, event, matcher, f"luckperms.{cmd}.{suffix}"):
            return
        client = get_backend()
        if client is None:
            tracker = _tracker(matcher)
            if tracker is not None:
                tracker.uninitialized()
            await matcher.send("官方服务还没有初始化完成，请稍后再试。")
            return
        entity_id = _subject(args[0]) if cmd == "user" else _name(args[0])
        if cmd == 'group' and action not in {'info', 'check', 'listmembers'} and not (action in {'permission', 'parent'} and tail[0].lower() in {'info', 'check'}):
            _guard_group(cmd, entity_id)
        if cmd == "track":
            await _cmd_track(matcher, client, entity_id, [action, *tail])
        else:
            await _cmd_entity(matcher, client, cmd, entity_id, action, tail, args[0],
                              nickname=await _self_nickname(bot, event, entity_id))
        return
    list_kinds = {"listusers": "user", "listgroups": "group", "listtracks": "track"}
    if cmd in list_kinds:
        node = f"luckperms.{list_kinds[cmd]}.list"
    elif cmd in {"info", "sync", "check", "tree", "find", "log"}:
        node = f"luckperms.{cmd}"
    else:
        if await _check_lp(bot, event, matcher, "luckperms.help"):
            await matcher.send("没有这条命令。用 /lp help 查看用法。")
        return
    if not await _check_lp(bot, event, matcher, node):
        return
    client = get_backend()
    if client is None:
        tracker = _tracker(matcher)
        if tracker is not None:
            tracker.uninitialized()
        await matcher.send("官方服务还没有初始化完成，请稍后再试。")
        return
    if cmd in list_kinds:
        _need(args, 0, "list", 0)
        method = {"user": client.list_users, "group": client.list_groups, "track": client.list_tracks}[list_kinds[cmd]]
        await matcher.send(_dump(await _run(matcher, "read", method)))
    elif cmd == "info":
        _need(args, 0, "info", 0)
        await matcher.send("官方服务健康检查：\n" + _dump(await _run(matcher, "health", client.health)))
    elif cmd == "sync":
        _need(args, 0, "sync [user]", 1)
        await _run(matcher, "write", client.push_update, _subject(args[0]) if args else None, write=True)
        await matcher.send("官方已接受同步请求。这只是推送确认，同步可能尚未完成。")
    elif cmd == "check":
        _need(args, 2, "check <user> <node> [context ...]")
        await _cmd_check(matcher, client, _subject(args[0]), args[1], args[2:])
    elif cmd == "tree":
        _need(args, 2, "tree <user|group> <id>", 2)
        if args[0] not in {"user", "group"}:
            raise CommandUsageError("tree <user|group> <id>")
        target = _subject(args[1]) if args[0] == "user" else _name(args[1])
        nodes = await _run(matcher, "read", client.get_nodes, args[0], target, entity=True)
        await matcher.send("只列出官方直接节点，不展开继承：\n" + _dump([n.to_payload() for n in nodes]))
    elif cmd == "find":
        _need(args, 1, "find <节点>", 1)
        report = await _run(matcher, "read", find_node_holders, client, args[0])
        await matcher.send(_format_holders(report, await _run(matcher, "read", _identity_names, client)))
    elif cmd == "log":
        await _cmd_log(matcher, client, args)


async def _self_nickname(bot, event, entity_id):
    """The sender's own nickname, and only when the target is that sender.

    A nickname belongs to the account that chose it. Writing the operator's
    nickname onto somebody else's subject would label a real person with a name
    they never used, so a mismatched target yields None and the deterministic
    placeholder stands.
    """
    try:
        from ..adapter.identity import get_resolver, subject_uuid
        resolver = get_resolver()
        if resolver is None:
            return None
        if subject_uuid(await resolver.resolve(bot, event)) != entity_id:
            return None
        nickname = getattr(getattr(event, "sender", None), "nickname", None)
        return nickname if isinstance(nickname, str) and nickname.strip() else None
    except Exception:
        return None


async def _cmd_entity(matcher, client, kind, entity_id, action, args, selector=None, nickname=None):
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
    if action == "identity":
        return await _cmd_identity(matcher, client, entity_id, selector, args, nickname)
    if action == "meta":
        return await _cmd_meta(matcher, client, entity_id, kind == "user", args)
    if action in {"create", "delete", "info"}:
        _need(args, 0, f"{action}", 0)
        if action == "create":
            if kind == "user":
                # Validate the identity before the first write: a rejected
                # identity must not leave behind a user nobody can name again.
                identity = _identity_nodes_for(selector)
                # The platform account is the one label we can prove; a nickname
                # only when the operator is that person.
                label = (_identity_nodes_for(selector)[1].key.split(".")[2]
                         if identity else None) or nickname
                result = await _run(matcher, "write", client.create_user, entity_id,
                                    _username(label) if label else subject_username(entity_id), write=True)
                if identity:
                    await _run(matcher, "add", client.add_nodes, "user", entity_id, identity, "none", write=True)
            else:
                result = await _run(matcher, "write", client.create_group, entity_id, write=True)
            await matcher.send("官方返回的创建结果：\n" + _dump(result))
        elif action == "delete":
            await _run(matcher, "write", getattr(client, f"delete_{kind}"), entity_id, write=True)
            await matcher.send("官方删除请求已完成。跨实体的级联清理不在保证范围内。")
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
        _need(args, 0, "listmembers", 0)
        await matcher.send("官方返回的继承节点搜索结果（不是推导出的有效成员）：\n" + _dump(await _run(matcher, "read", client.search_users, SearchQuery(group=entity_id))))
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
                raise CommandUsageError("权重必须是 32 位有符号整数。") from None
        else:
            value = args[0]
        nodes = await _run(matcher, "preread", client.get_nodes, kind, entity_id, entity=True)
        old = [n for n in nodes if n.type == ("weight" if action == "setweight" else "display_name") and n.key.lower().startswith(prefix) and n.expiry is None and _context_key(n.contexts) == _context_key(context)]
        await _replace_selected(matcher, client, kind, entity_id, old, PermissionNode(key=prefix + value, contexts=context))


META_ACTIONS = ("info", "set", "unset", "settemp", "unsettemp", "clear",
                "addprefix", "setprefix", "removeprefix",
                "addsuffix", "setsuffix", "removesuffix",
                "addtempprefix", "settempprefix", "removetempprefix",
                "addtempsuffix", "settempsuffix", "removetempsuffix")


def _meta_parts(action):
    """Split one meta sub-action into (kind, operation, temporary).

    Names are fixed by META_ACTIONS, so the split is literal rather than a search:
    "unsettemp" must not be read as an unset of a key called "temp".
    """
    for node_type in ("prefix", "suffix"):
        if action.endswith(node_type):
            stem = action[: -len(node_type)]
            temporary = stem.endswith("temp")
            return node_type, stem[: -4] if temporary else stem, temporary
    temporary = action.endswith("temp")
    return "meta", action[: -4] if temporary else action, temporary


def _meta_slice(action, tail):
    """Context offset, duration offset and whether a duration is expected."""
    _, operation, temporary = _meta_parts(action)
    node_type, _, _ = _meta_parts(action)
    if node_type != "meta":
        if operation == "remove":
            return len(tail), None, None
        if operation == "add":
            return (2 if temporary else 1), (1 if temporary else None), temporary
        return (3 if temporary else 2), (2 if temporary else None), temporary
    if operation == "unset":
        return len(tail), None, None
    return (3 if temporary else 2), (2 if temporary else None), temporary


async def _cmd_meta(matcher, client, entity_id, is_user, args):
    kind = "user" if is_user else "group"
    _need(args, 1, "meta info|set|unset|settemp|unsettemp|clear|add|set|remove prefix|suffix ...")
    action = args[0].lower()
    tail = args[1:]
    if action not in META_ACTIONS:
        raise CommandUsageError("不支持这个 meta 操作。用 /lp help 查看用法。")
    node_type, operation, temporary = _meta_parts(action)
    nodes = await _run(matcher, "preread", client.get_nodes, kind, entity_id, entity=True)

    if node_type == "meta" and operation in {"info", "clear"}:
        _need(tail, 0, f"meta {operation}", 0)
        existing = [n for n in nodes if n.type in {"meta", "prefix", "suffix"}]
        if operation == "info":
            await matcher.send(_dump([n.to_payload() for n in existing]))
            return
        return await _remove_selected(matcher, client, kind, entity_id, existing)

    context_at, duration_at, needs_duration = _meta_slice(action, tail)
    if needs_duration:
        _need(tail, context_at, f"meta {action} 还需要一个时长")
    context = _parse_context(tail[context_at:])

    if node_type == "meta":
        _need(tail, 1, f"meta {action} <键> [值]")
        key = _meta_segment(tail[0], "键")
        selected = [n for n in nodes if n.type == "meta"
                    and len(p := n.key.split(".")) == 3 and p[0] == "meta" and p[1] == key
                    and (n.expiry is not None) == temporary
                    and _context_key(n.contexts) == _context_key(context)]
        if operation == "unset":
            return await _remove_selected(matcher, client, kind, entity_id, selected)
        _need(tail, context_at, f"meta {action} <键> <值>")
        node = PermissionNode(
            key=f"meta.{key}.{_meta_text(tail[1])}",
            expiry=int(time.time()) + _parse_duration(tail[duration_at]) if needs_duration else None,
            contexts=context, type="meta")
        return await _replace_selected(matcher, client, kind, entity_id, selected, node)

    # Prefix/suffix: the priority lives inside the key, so "set" replaces that
    # priority, "add" appends above everything already stored, "remove" drops it.
    if operation == "remove":
        _need(tail, 1, f"meta {action} <优先级>")
        priority = str(_meta_priority(tail[0]))
        chosen = [n for n in nodes if n.type == node_type and n.key.split(".")[1] == priority
                  and (n.expiry is not None) == temporary
                  and _context_key(n.contexts) == _context_key(context)]
        return await _remove_selected(matcher, client, kind, entity_id, chosen)
    if operation == "add":
        _need(tail, 1, f"meta {action} <文本>")
        text = _meta_text(tail[0])
        peers = [n for n in nodes if n.type == node_type
                 and _context_key(n.contexts) == _context_key(context)]
        priority = str(max([int(n.key.split(".")[1]) for n in peers], default=0) + 1)
        selected = []
    else:
        _need(tail, 2, f"meta {action} <优先级> <文本>")
        priority, text = str(_meta_priority(tail[0])), _meta_text(tail[1])
        selected = [n for n in nodes if n.type == node_type and n.key.split(".")[1] == priority
                    and (n.expiry is not None) == temporary
                    and _context_key(n.contexts) == _context_key(context)]
    node = PermissionNode(
        key=f"{node_type}.{priority}.{text}",
        expiry=int(time.time()) + _parse_duration(tail[duration_at]) if needs_duration else None,
        contexts=context, type=node_type)
    return await _replace_selected(matcher, client, kind, entity_id, selected, node)


async def _remove_selected(matcher, client, kind, entity_id, selected):
    _guard_nodes(kind, entity_id, selected)
    if not selected:
        await matcher.send("没有匹配到节点。这次没有发出写请求。")
        return
    await _run(matcher, "remove", client.remove_nodes, kind, entity_id, selected, write=True)
    await matcher.send(f"官方精确删除已完成（{len(selected)} 个节点）。这批写入逐步执行，请按需核对。")


async def _replace_selected(matcher, client, kind, entity_id, selected, new_node):
    _guard_nodes(kind, entity_id, [*selected, new_node])
    # No full PUT: unrelated contexts/nodes and concurrent additions must survive.
    if selected:
        try:
            await _run(matcher, "remove", client.remove_nodes, kind, entity_id, selected, write=True)
        except Exception as exc:
            tracker = _tracker(matcher) or OperationTracker(phase="remove", write_attempted=True)
            result = tracker.result or tracker.fail(exc)
            await matcher.send("替换未完成：删除失败，添加未执行。原因：" + _error_text(result))
            return
    try:
        await _run(matcher, "add", client.add_nodes, kind, entity_id, [new_node], merge_strategy="none", write=True)
    except Exception as exc:
        tracker = _tracker(matcher) or OperationTracker(phase="add", write_attempted=True, completed_steps=["remove"] if selected else [])
        result = tracker.result or tracker.fail(exc)
        await matcher.send("替换只完成一半：旧节点已删除，新节点结果未知。请查询官方状态，然后手动补齐。原因：" + _error_text(result))
        return
    await matcher.send("官方节点写入请求已完成。读取、删除、添加这三步各自独立。失败后需要你手动恢复。")


async def _cmd_permission(matcher, client, entity_id, is_user, args):
    kind = "user" if is_user else "group"
    _need(args, 1, "permission info|check|set|unset|settemp|unsettemp")
    action = args[0].lower()
    tail = args[1:]
    if action == "check":
        _need(tail, 1, "permission check <node> [context ...]")
        return await _cmd_check(matcher, client, entity_id, tail[0], tail[1:], kind=kind)
    if action == "info":
        _need(tail, 0, "permission info", 0)
        nodes = await _run(matcher, "read", client.get_nodes, kind, entity_id, entity=True)
        await matcher.send(_dump([n.to_payload() for n in nodes]))
        return
    if action not in {"set", "unset", "settemp", "unsettemp"}:
        raise CommandUsageError("不支持这个 permission 操作。")
    _need(tail, 1, "还需要一个节点 key。用 /lp help 查看用法")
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
        _need(tail, 0, "parent info", 0)
        nodes = await _run(matcher, "read", client.get_nodes, kind, entity_id, entity=True)
        await matcher.send(_dump([n.to_payload() for n in nodes if n.key.startswith("group.")]))
        return
    if action not in {"add", "remove", "set", "clear"}:
        raise CommandUsageError("不支持这个 parent 操作。")
    if action != "clear":
        _need(tail, 1, "parent add|remove|set <group> [context ...]")
        if _reserved_group(tail[0]):
            raise CommandUsageError('不能手动修改内建环境名单组的继承或轨道。')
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
        await matcher.send("官方永久继承节点添加请求已完成（非原子写入）。")
    else:
        await _replace_selected(matcher, client, kind, entity_id, selected, new_node)


async def _cmd_check(matcher, client, entity_id, node_key, ctx_args, *, kind="user"):
    options = QueryOptions(contexts=_parse_context(ctx_args))
    decision = await _run(matcher, "permission_check", client.check, entity_id, node_key, options, kind=kind)
    await matcher.send(f"官方结果: {decision.result}\n命中节点: " + _dump(decision.node.to_payload() if decision.node else None))


async def _cmd_identity(matcher, client, entity_id, selector, args, nickname=None):
    """Read or repair the account meta behind a subject.

    ``create`` is the only other writer, so a user created straight in LuckPerms
    has no readable account anywhere. Re-pointing a subject at another account
    removes the old pair first: ``read_identity`` rejects conflicting duplicates
    instead of picking one, so leaving both would make the subject unnamed.
    """
    sub = args[0].lower() if args else ""
    if sub not in {"set", "info"}:
        raise CommandUsageError("用法：/lp user <标识> identity set [昵称]|info")
    current = await _run(matcher, "read", client.get_nodes, "user", entity_id)
    before = read_identity(entity_id, current)
    if sub == "info":
        if before is None:
            await matcher.send("这个主体没有记录平台账号。用 /lp user <QQ号> identity set 补写。")
            return
        await matcher.send(f"平台：{before[0]}\n账号：{before[1]}")
        return
    nodes = _identity_nodes_for(selector)
    if nodes is None:
        raise CommandUsageError("标识里没有平台账号可写入。用 QQ 号或 platform:<平台>:<账号> 指定。")
    expected = (nodes[0].key.split(".")[2], nodes[1].key.split(".")[2])
    stale = [node for node in current if node.type == "meta"
             and len(parts := node.key.split(".")) == 3 and parts[0] == "meta"
             and parts[1] in IDENTITY_META_KEYS]
    if stale:
        await _run(matcher, "remove", client.remove_nodes, "user", entity_id, stale, write=True)
    await _run(matcher, "add", client.add_nodes, "user", entity_id, nodes, "none", write=True)
    after = read_identity(entity_id, await _run(matcher, "read", client.get_nodes, "user", entity_id))
    if after != expected:
        await matcher.send("身份节点已提交，但读回结果与预期不一致。请检查官方存储，不要重复写入。")
        return
    notice = ""
    # An explicit argument lets an operator label somebody else; otherwise only
    # the sender's own nickname is trustworthy enough to use.
    label = args[1] if len(args) > 1 else nickname
    if label is not None:
        # The official username is a display label capped at 16 characters; the
        # authoritative identity stays in the two meta nodes written above.
        username = _username(label)
    else:
        # Unprovable sender: label the subject with its platform account instead.
        # Stable, unique and verifiable, unlike a placeholder or an unverified name.
        username = _username(after[1])
    outcome = await _run(matcher, "write", client.create_user, entity_id, username, write=True)
    if "OTHER_UNIQUE_IDS_PRESENT_FOR_USERNAME" in (outcome.get("outcomes") or []):
        notice = f"\n昵称 {username} 已被其他主体占用，用户名未写入。"
    else:
        notice = f"\n用户名已更新为 {username}。"
    await matcher.send(f"身份已写入并读回确认：平台 {after[0]}，账号 {after[1]}。{notice}")


def _identity_nodes_for(selector):
    """Direct identity meta nodes for one user selector; None for a bare UUID.

    A ``uuid:`` selector names a subject without naming a platform account, so
    there is nothing to record and nothing to guess.
    """
    if selector is None or selector.startswith("uuid:"):
        return None
    try:
        if selector.startswith("platform:"):
            parts = selector.split(":", 2)
            return identity_nodes(parts[2], parts[1])
        return identity_nodes(selector)
    except ValueError:
        raise CommandUsageError("用户标识无法写入身份节点：平台名与用户ID不能为空，也不能含点号。") from None


async def _identity_names(client):
    """subject -> readable account, built from direct identity meta only.

    Two searches cover every subject at once. Each search returns just the meta
    node it matched, so both halves are merged before read_identity's self-check
    can accept them.
    """
    merged = {}
    for meta_key in IDENTITY_META_KEYS:
        for item in await client.search_users(SearchQuery(meta_key=meta_key)):
            merged.setdefault(item["uniqueId"], []).extend(item["results"])
    names = {}
    for subject, payloads in merged.items():
        identity = read_identity(subject, [PermissionNode.from_payload(node) for node in payloads])
        if identity is not None:
            platform, user_id = identity
            names[subject] = user_id if platform == "onebot_v11" else f"{platform}:{user_id}"
    return names


def _format_holders(report, names):
    def entry(subject, nodes=None):
        item = {"subject": "uuid:" + subject, "identity": names.get(subject)}
        if nodes is not None:
            item["nodes"] = [node.to_payload() for node in nodes]
        return item
    payload = {
        "node": report.node_key,
        "direct_users": [entry(subject, nodes) for subject, nodes in sorted(report.users.items())],
        "direct_groups": [{"group": group, "nodes": [node.to_payload() for node in nodes]}
                          for group, nodes in sorted(report.groups.items())],
        "group_members": {group: [entry(subject) for subject in members]
                          for group, members in sorted(report.members.items())},
        "subject_count": len(report.subjects),
    }
    return ("只覆盖已存储的直接节点与一级组成员；多级继承、通配符（如 a.*）和上下文筛选都不在结果内。\n"
            + _dump(payload))


LOG_PAGE_SIZE = 10


def _format_actions(payload, page):
    entries = payload.get("entries") or []
    if not entries:
        return "官方没有返回记录。如果这里应该有记录，检查后端的 action-log 是否启用。"
    lines = [f"共 {payload.get('overallSize', 0)} 条，第 {page} 页（每页 {LOG_PAGE_SIZE} 条）"]
    for entry in entries:
        target = entry["target"]
        stamp = entry.get("timestamp")
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp)) if isinstance(stamp, int) else "时间未知"
        lines.append(f"{when}  {entry['source']['name']} -> {target['type']}:{target['name']}  {entry['description'][:120]}")
    return "\n".join(lines)


async def _cmd_log(matcher, client, args):
    _need(args, 0, "log [page <页码>|user|group|track|search <值>]", 2)
    page, selector = 1, None
    if args:
        kind = args[0].lower()
        if kind == "page":
            _need(args, 2, "log page <页码>", 2)
            try:
                page = int(args[1])
            except ValueError:
                raise CommandUsageError("页码必须是正整数。") from None
            if page < 1:
                raise CommandUsageError("页码必须是正整数。")
        elif kind in {"user", "group", "track", "search"}:
            _need(args, 2, f"log {kind} <值>", 2)
            selector = (kind, args[1])
        else:
            raise CommandUsageError("log 只接受 page、user、group、track、search。")
    query = {"page_size": LOG_PAGE_SIZE, "page_number": page}
    if selector is not None:
        kind, value = selector
        if kind == "user":
            query["user"] = _subject(value)
        elif kind == "search":
            query["search"] = value
        else:
            query[kind] = _name(value)
    await matcher.send(_format_actions(
        await _run(matcher, "read", client.query_actions, ActionQuery(**query)), page))


async def _cmd_track(matcher, client, name, args):
    action, tail = args[0], args[1:]
    if action in {"create", "delete", "info", "clear"}:
        _need(tail, 0, f"track {action}", 0)
    if action == "create":
        await matcher.send("官方创建结果:\n" + _dump(await _run(matcher, "write", client.create_track, name, write=True)))
    elif action == "delete":
        await _run(matcher, "write", client.delete_track, name, write=True)
        await matcher.send("官方轨道的删除请求已完成。")
    elif action == "info":
        await matcher.send(_dump(await _run(matcher, "read", client.get_track, name, entity=True)))
    else:
        if action == "set":
            groups = [_name(g) for g in tail]
            if len(set(groups)) != len(groups):
                raise CommandUsageError("轨道里的组名不能重复。")
        elif action == "clear":
            groups = []
        elif action in {"append", "remove"}:
            _need(tail, 1, f"track {action} <group>", 1)
            if _reserved_group(tail[0]):
                raise CommandUsageError('不能手动修改内建环境名单组的继承或轨道。')
            group = _name(tail[0])
            current = await _run(matcher, "preread", client.get_track, name, entity=True)
            groups = list(current["groups"])
            if action == "append":
                if group in groups:
                    await matcher.send("这个组已经在轨道里了，未写入。")
                    return
                groups.append(group)
            else:
                if group not in groups:
                    await matcher.send("轨道里没有这个组。这次没有写入。")
                    return
                groups.remove(group)
        else:
            raise CommandUsageError("不支持这个 track 操作。")
        if any(_reserved_group(group) for group in groups):
            raise CommandUsageError('轨道里不能包含内建环境名单组。')
        for group in groups:
            await _run(matcher, "preread", client.get_group, group, entity=True)
        await _run(matcher, "write", client.update_track, name, groups, write=True)
        await matcher.send("官方轨道的 groups 已更新。读取和更新是非原子的，并发修改可能互相覆盖。")
