"""Process-local manual/realtime coordination; Java remains final authority.

No editor payload, permission evaluation or remote write retry lives here. A
session is selected only by the freshly checked owner UUID and bot ID. Local
locks supplement, but never replace, Java TTL/replay/whole-batch authorization.
"""
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from contextvars import ContextVar
from typing import Protocol
from uuid import UUID

from ..adapter import context as context_adapter
from ..adapter import permission as permission_adapter
from ..adapter.identity import canonical_platform, get_resolver, subject_for_user, subject_uuid
from ..backend.models import ContextSet
from ..core.registry import NodeRegistry
from ..message import msg, format_fault, report_fault
from ..faults import Fault, OperationResult, CheckResult
from .bridge import (BridgeProtocolError, _NONCE, validate_events,
                     bridge_operation_result, _wire_fault, _secondary, _scope)

_CODE = re.compile(r"[A-Za-z0-9]{1,128}\Z", re.ASCII)
_DENIED = "你没有执行这条命令的权限节点"
_UNKNOWN = "应用结果未知，可能已有变更。请先查询官方状态，再决定下一步。"


def _rate_limited_notice(result: OperationResult) -> str | None:
    """Fixed cooldown notice; it never restates or replaces the real outcome."""
    fault = result.fault
    if not isinstance(fault, Fault) or fault.code != "rate_limited":
        return None
    wait = fault.retry_after
    import math
    seconds = math.ceil(wait) if wait is not None and wait > 0 else 0
    wait_text = f"等待 {seconds} 秒后再操作。" if seconds else "等服务解除限流后再操作。"
    if result.outcome == "rejected" and not result.write_attempted:
        return "官方编辑桥正在限流，这次请求没有执行。" + wait_text
    state = "仅部分应用" if result.outcome == "partial" else "结果未知，可能已有变更"
    return "官方编辑桥正在限流，这次" + state + "。" + wait_text + "请先查询官方状态，再决定下一步。"


@dataclass
class _Execution:
    phase: str
    result: OperationResult = field(default_factory=lambda: OperationResult("not_started", False))


_execution: ContextVar[_Execution | None] = ContextVar("editor_execution", default=None)
_last_result: ContextVar[tuple[object, object, OperationResult] | None] = ContextVar("editor_result", default=None)


def _finish(text: str, result: OperationResult) -> str:
    box = _execution.get()
    if box is not None:
        box.result = result
    if result.fault:
        report_fault(result.fault, result)
    for fault in result.secondary:
        report_fault(fault, result)
    return text


def _drift_notice(data) -> str:
    """Advisory only: name the holders that moved since the session opened."""
    names = data.get("warnings") if isinstance(data, dict) else None
    if not names:
        return ""
    return "\n注意：会话打开后这些主体被改动过，本次应用已覆盖对方修改：" + "、".join(names)


def _failure(error: Exception, phase: str) -> OperationResult:
    result = getattr(error, "result", None)
    if isinstance(result, OperationResult):
        return result
    fault = getattr(error, "fault", None)
    if not isinstance(fault, Fault):
        fault = Fault("internal", phase, "command")
    elif fault.phase == "read":
        fault = replace(fault, phase=phase)
    # A local call boundary may have sent a write; raw HTTP status is not proof.
    return OperationResult("unknown", True, fault=fault)


class EditorBridge(Protocol):
    async def create_session(self, owner: str, bot_id: str, contexts: ContextSet,
                             scope: Mapping, known_permissions=(), *,
                             context_hints=None, members=()) -> dict: ...
    async def apply(self, session_id: str, code: str, owner: str,
                    bot_id: str, contexts: ContextSet) -> dict: ...
    async def trust(self, session_id: str, nonce: str, owner: str,
                    bot_id: str, contexts: ContextSet) -> dict: ...
    async def events(self, session_id: str, owner: str,
                     bot_id: str, contexts: ContextSet) -> dict: ...
    async def close(self) -> None: ...


@dataclass
class _Session:
    session_id: str
    owner: str
    bot_id: str
    expires_at: int
    scope: dict
    state: str = "ready"
    realtime: bool = False
    generation: int = 0
    result: OperationResult | None = None
    trust_result: OperationResult | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def blocked_result(self) -> OperationResult | None:
        return next((result for result in (self.result, self.trust_result)
                     if result is not None and result.outcome in {"partial", "unknown"}), None)


class EditorSessionManager:
    """Explicitly injected singleton; at most one current session per owner/bot.

    ``open``/``apply`` return safe Chinese feedback. Handlers send it in the
    initiating chat; this does not claim private-message delivery. Server expiry
    is authoritative. Reopening invalidates the previous local ready session,
    but cannot invalidate its server record; Java still enforces payload binding.
    """

    def __init__(self, bridge: EditorBridge, max_sessions: int = 1024):
        if type(max_sessions) is not int or max_sessions <= 0:
            raise ValueError("max_sessions must be a positive integer")
        self.bridge = bridge
        self.max_sessions = max_sessions
        self._sessions: dict[str, _Session] = {}
        self._current: dict[tuple[str, str], str] = {}
        self._lock = asyncio.Lock()
        self._closed = False
        self._listeners: dict[tuple[str, str], asyncio.Task] = {}
        # Track cancelled superseded tasks too, until shutdown awaits cleanup.
        self._listener_tasks: set[asyncio.Task] = set()
        self._poll_interval = 2.0

    def get_result(self) -> OperationResult | None:
        snapshot = _last_result.get()
        return snapshot[2] if snapshot is not None and snapshot[0] is self and snapshot[1] is asyncio.current_task() else None

    def record_delivery(self, result: OperationResult, delivered: bool) -> OperationResult:
        fault = Fault("transport", "send", "message")
        updated = replace(result, delivery="sent" if delivered else "failed",
                          secondary=result.secondary + (() if delivered else (fault,)))
        _last_result.set((self, asyncio.current_task(), updated))
        for session in self._sessions.values():
            if session.result is result:
                session.result = updated
            if session.trust_result is result:
                session.trust_result = updated
        if not delivered:
            report_fault(fault, updated)
        return updated

    async def _execute(self, phase, bot, event, argument, **kwargs):
        box = _Execution(phase)
        token = _execution.set(box)
        try:
            text = await getattr(self, "_" + phase)(bot, event, argument, **kwargs)
            return text, box.result
        finally:
            _last_result.set((self, asyncio.current_task(), box.result))
            _execution.reset(token)

    async def open_result(self, bot, event, scope: Mapping) -> OperationResult:
        return (await self._execute("open", bot, event, scope))[1]

    async def trust_result(self, bot, event, nonce: str) -> OperationResult:
        return (await self._execute("trust", bot, event, nonce))[1]

    async def apply_result(self, bot, event, code: str, *, session_id=None) -> OperationResult:
        return (await self._execute("apply", bot, event, code, session_id=session_id))[1]

    async def open(self, bot, event, scope: Mapping) -> str:
        return (await self._execute("open", bot, event, scope))[0]

    async def trust(self, bot, event, nonce: str) -> str:
        return (await self._execute("trust", bot, event, nonce))[0]

    async def apply(self, bot, event, code: str, *, session_id=None, force: bool = False) -> str:
        return (await self._execute("apply", bot, event, code, session_id=session_id, force=force))[0]

    async def _authorize(self, bot, event, permission: str):
        try:
            if not await permission_adapter.check_permission(bot, event, permission):
                checked = permission_adapter.get_check_result()
                fault = checked.fault if isinstance(checked, CheckResult) else None
                _finish(msg(format_fault(fault)) if fault else msg("permission_denied"),
                        OperationResult("not_started" if fault else "rejected", False, fault=fault))
                return None
            ctx = context_adapter.get_context()
            if (ctx is None or ctx.query_options.mode != "contextual"
                    or ctx.matched_node != permission):
                _finish(msg("fault_context"), OperationResult("not_started", False, fault=Fault("context", "context", "adapter")))
                return None
            owner = str(UUID(ctx.subject_id))
            # Consume the identity from THIS check, not an event ID or cached UUID.
            if owner != ctx.subject_id or subject_uuid(ctx.identity) != owner:
                _finish(msg("fault_identity"), OperationResult("not_started", False, fault=Fault("identity", "identity", "adapter")))
                return None
            bot_id = str(bot.self_id)
            if not bot_id or not isinstance(ctx.query_options.contexts, ContextSet):
                _finish(msg("fault_context"), OperationResult("not_started", False, fault=Fault("context", "context", "adapter")))
                return None
            return owner, bot_id, ctx.query_options.contexts
        except asyncio.CancelledError:
            raise
        except Exception:
            _finish(msg("fault_internal"), OperationResult("not_started", False, fault=Fault("internal", "permission_check", "adapter")))
            return None

    def _prune(self) -> None:
        now = time.time()
        for session_id, session in list(self._sessions.items()):
            if session.state != "applying" and session.expires_at <= now:
                del self._sessions[session_id]
                key = (session.owner, session.bot_id)
                if self._current.get(key) == session_id:
                    del self._current[key]
                    listener = self._listeners.pop(key, None)
                    if listener is not None:
                        listener.cancel()

    def _start_listener(self, key, session, bot, event, contexts):
        previous = self._listeners.pop(key, None)
        if previous is not None:
            previous.cancel()  # Never await a task while holding the global lock.
        task = asyncio.create_task(self._listen(key, session, bot, event, contexts))
        self._listeners[key] = task
        self._listener_tasks.add(task)
        def settled(done):
            self._listener_tasks.discard(done)
            if done.cancelled():
                report_fault(Fault("unavailable", "events", "lifecycle"), session.result)
            elif done.exception() is not None:
                report_fault(Fault("internal", "events", "lifecycle"), session.result)
        task.add_done_callback(settled)

    async def _send(self, bot, event, text: str, session=None) -> None:
        try:
            await bot.send(event, text)
        except asyncio.CancelledError:
            if session is not None and session.result is not None:
                session.result = self.record_delivery(session.result, False)
            raise
        except Exception:
            if session is not None and session.result is not None:
                session.result = self.record_delivery(session.result, False)
            else:
                report_fault(Fault("transport", "send", "message"))
        else:
            if session is not None and session.result is not None:
                session.result = self.record_delivery(session.result, True)

    async def _listen(self, key, session, bot, event, contexts) -> None:
        task = asyncio.current_task()
        token = _execution.set(None)
        try:
            while True:
                await asyncio.sleep(self._poll_interval)
                check_box = _Execution("events")
                check_token = _execution.set(check_box)
                try:
                    binding = await self._authorize(bot, event, "luckperms.editor")
                finally:
                    _execution.reset(check_token)
                if binding is None or binding[:2] != key:
                    report_fault(check_box.result.fault or Fault("authorization", "permission_check", "adapter"), session.result)
                    await self._send(bot, event, "编辑器实时监听已停止。官方权限检查拒绝了这次查询。")
                    return
                async with session.lock:
                    async with self._lock:
                        if (self._closed or self._listeners.get(key) is not task
                                or self._current.get(key) != session.session_id):
                            return
                        if session.expires_at <= time.time():
                            if session.result is None:
                                session.state = "failed"
                            report_fault(Fault("unavailable", "events", "lifecycle"), session.result)
                            return
                        if session.state in {"unknown", "failed"} or session.blocked_result is not None:
                            return
                        if session.state == "applying":
                            continue
                        requested_id = session.session_id
                    # No new chat event exists: preserve creation-time context;
                    # central checks and Java refresh current official permissions.
                    data = validate_events(await self.bridge.events(
                        requested_id, key[0], key[1], contexts), requested_id)
                    messages = []
                    async with self._lock:
                        if (self._closed or self._listeners.get(key) is not task
                                or self._current.get(key) != requested_id):
                            return
                        current = data["currentSessionId"]
                        followups = [e["newSessionId"] for e in data["events"] if "newSessionId" in e]
                        # Only a typed successful event may advance this owner's
                        # generation; a foreign/current-only ID cannot select one.
                        if current != requested_id and (not followups or followups[-1] != current):
                            raise ValueError("unbound editor generation")
                        terminal = False
                        if current != requested_id and (current in self._sessions or
                                (session.result is not None and session.result.outcome != "completed")):
                            raise ValueError("invalid editor followup")
                        top_secondary = _secondary(data.get("secondary", []), "events")
                        if session.result is not None and top_secondary:
                            session.result = replace(session.result, secondary=session.result.secondary + top_secondary)
                        for reason in top_secondary:
                            report_fault(reason, session.result)
                        for item in data["events"]:
                            kind = item["type"]
                            if kind == "trust_required":
                                browser = item.get("browser", "")
                                hint = f"（浏览器：{browser}）" if browser else ""
                                messages.append("编辑器请求连接" + hint + "。仅在确认这是你打开的页面后，在当前聊天发送 /lp trusteditor " + item["nonce"] + "；请勿转发验证码。")
                            elif kind == "connected":
                                messages.append("编辑器已通过官方信任连接；网页保存结果将在当前聊天回显，并非私聊发送。")
                            elif kind in {"applied", "partial", "unknown"}:
                                if session.result is None:
                                    outcome = "completed" if kind == "applied" else kind
                                    fault = _wire_fault(item["fault"], route="apply") if "fault" in item else (None if kind == "applied" else Fault("unavailable", "apply", "bridge"))
                                    session.result = OperationResult(outcome, True, ("apply",) if outcome == "completed" else (), fault)
                                    session.state = "unknown" if kind == "unknown" else "completed"
                                terminal = terminal or kind in {"partial", "unknown"}
                                messages.append(msg("editor_" + ("applied" if session.result.outcome == "completed" else session.result.outcome)))
                            elif kind in {"rejected", "closed"}:
                                terminal = True
                                if session.result is None:
                                    if kind == "rejected":
                                        fault = _wire_fault(item["fault"], route="apply") if "fault" in item else Fault("authorization", "apply", "bridge")
                                        session.result = OperationResult("rejected", False, fault=fault)
                                    session.state = "failed"
                                if session.result is not None and session.result.outcome in {"partial", "unknown"}:
                                    messages.append(msg("editor_" + session.result.outcome))
                                elif session.result is not None and session.result.outcome == "completed":
                                    messages.append("变更已应用，会话连接已关闭。请查询官方状态确认结果。")
                                else:
                                    # "closed" is the bridge giving up, not the operator
                                    # closing anything, so name the side that ended it.
                                    messages.append("编辑器连接已断开，本次编辑未应用。请重新打开编辑器。"
                                                    if kind == "closed" else "编辑请求被拒绝。请重新打开编辑器。")
                            elif kind == "followup_failed":
                                terminal = True
                                if session.result is None:
                                    session.result = OperationResult("completed", True, ("apply",))
                                    session.state = "completed"
                                messages.append(msg("editor_" + session.result.outcome) if session.result.outcome in {"partial", "unknown"} else "变更已应用，但后续会话创建失败。请查询官方状态，然后重新打开编辑器。")
                            secondary = _secondary(item.get("secondary", []), "events", followup=kind == "followup_failed")
                            if secondary and session.result is not None:
                                session.result = replace(session.result, secondary=session.result.secondary + secondary)
                            if session.result is not None and session.result.fault:
                                report_fault(session.result.fault, session.result)
                            for reason in secondary:
                                report_fault(reason, session.result)
                        if current != requested_id and not terminal:
                            if current in self._sessions:
                                raise ValueError("invalid editor followup")
                            del self._sessions[requested_id]
                            session = _Session(current, key[0], key[1], data["expiresAt"],
                                               session.scope, realtime=True, generation=session.generation + 1)
                            self._sessions[current] = session
                            self._current[key] = current
                    for text in messages:
                        await self._send(bot, event, text, session)
                    if terminal:
                        return
        except asyncio.CancelledError:
            report_fault(Fault("unavailable", "events", "lifecycle"), session.result)
            raise
        except Exception as error:
            fault = getattr(error, "fault", None)
            if not isinstance(fault, Fault):
                fault = Fault("internal", "events", "command")
            elif fault.phase == "read":
                fault = replace(fault, phase="events")
            report_fault(fault, session.result)
            async with self._lock:
                if self._listeners.get(key) is task and self._current.get(key) == session.session_id:
                    if session.state == "ready":
                        session.state = "failed"
            await self._send(bot, event, "编辑器实时监听已停止。请查询官方状态，然后重新打开编辑器。")
        finally:
            _execution.reset(token)
            if self._listeners.get(key) is task:
                self._listeners.pop(key, None)

    async def _trust(self, bot, event, nonce: str) -> str:
        binding = await self._authorize(bot, event, "luckperms.trusteditor")
        if binding is None:
            result = _execution.get().result
            return msg(format_fault(result.fault)) if result.fault else msg('permission_denied')
        if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            return _finish("信任验证码须为 xxxx-xxxx 格式，每个 x 为小写十六进制字符（0至9、a至f）；不要提交链接。", OperationResult("not_started", False, fault=Fault("arguments", _execution.get().phase, "command", reason="argument_invalid")))
        owner, bot_id, contexts = binding
        key = (owner, bot_id)
        async with self._lock:
            session = self._sessions.get(self._current.get(key, ""))
            if self._closed:
                return _finish("编辑器服务未启用。", OperationResult("not_started", False, fault=Fault("not_initialized", _execution.get().phase, "command", reason="service_unavailable")))
            if session is None or not session.realtime:
                return _finish("未找到你在此机器人上的实时编辑会话，请先打开编辑器。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_missing")))
        async with session.lock:
            async with self._lock:
                if (self._closed or self._current.get(key) != session.session_id
                        or session.state != "ready" or session.expires_at <= time.time()):
                    return _finish("此编辑会话已结束或过期，请重新打开编辑器。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_terminal")))
            blocked = session.blocked_result
            if blocked is not None:
                return _finish("信任结果未知，可能已生效。请查询官方状态，然后决定下一步。", blocked)
            try:
                _execution.get().result = OperationResult("unknown", True)
                data = await self.bridge.trust(session.session_id, nonce, owner, bot_id, contexts)
                if data.get("sessionId") != session.session_id or data.get("status") not in {"trusted", "rejected", "partial", "unknown"}:
                    raise BridgeProtocolError("Invalid trust response")
                try:
                    result = bridge_operation_result(data, "trust")
                except (ValueError, TypeError, KeyError):
                    raise BridgeProtocolError("Invalid trust result") from None
            except asyncio.CancelledError:
                session.trust_result = OperationResult("unknown", True, fault=Fault("unavailable", "trust", "command"))
                _execution.get().result = session.trust_result
                raise
            except Exception as error:
                result = _failure(error, "trust")
            session.trust_result = result
            if result.outcome in {"partial", "unknown"}:
                return _finish(_rate_limited_notice(result)
                               or "信任结果未知，可能已生效。请查询官方状态，然后决定下一步。", result)
            if result.outcome == "rejected":
                return _finish(_rate_limited_notice(result)
                               or (msg(format_fault(result.fault)) if result.fault else "编辑器信任请求被拒。请确认当前页面和验证码。"), result)
            return _finish("官方已确认编辑器信任。请等待页面连接后保存。", result)

    async def _context_hints(self, bot, event, bot_id: str, owner: str) -> dict:
        """Candidate values for the page's context picker.

        Everyone who may open the editor already holds ``luckperms.editor`` and can
        read every group, user and node through it, so offering the ids this bot
        actually serves reveals nothing new. A picker that knows them is simply
        usable; an empty one forces every operator to recall ids by hand.
        """
        hints: dict[str, set[str]] = {"bot_id": {str(bot_id)}}
        identity = None
        try:
            from ..adapter.identity import get_resolver
            resolver = get_resolver()
            if resolver is not None:
                identity = await resolver.resolve(bot, event)
        except Exception:
            identity = None
        if identity is not None:
            hints.setdefault("platform", set()).add(canonical_platform(identity.platform))
            hints.setdefault("user_id", set()).add(identity.user_id)
            hints.setdefault("role", set()).add(identity.role)
            if identity.group_id:
                hints.setdefault("group_id", set()).add(identity.group_id)
        # Every room this bot serves, so a context can be picked rather than typed.
        try:
            groups = await bot.get_group_list()
            for entry in groups if isinstance(groups, list) else []:
                group_id = entry.get("group_id") if isinstance(entry, dict) else None
                if isinstance(group_id, int) and not isinstance(group_id, bool):
                    hints.setdefault("group_id", set()).add(str(group_id))
        except Exception:
            # A transport that cannot list rooms still opens the editor; the
            # picker just falls back to the ids known from this request.
            pass
        return {key: sorted(values) for key, values in hints.items() if values}

    async def _identity_of(self, bot, event):
        try:
            resolver = get_resolver()
            return await resolver.resolve(bot, event) if resolver is not None else None
        except Exception:
            return None

    async def _display_members(self, bot, event, identity) -> list:
        """Current people whose subjects can be offered in the page list.

        Display only: the bridge loads each entry with its name as a hint and
        writes nothing, so an unregistered member appears by label rather than as
        a bare subject. A group message contributes that room members; a private
        message contributes just the sender.
        """
        people = []
        group_id = getattr(identity, "group_id", None) if identity is not None else None
        try:
            if group_id:
                members = await bot.get_group_member_list(group_id=int(group_id))
                for entry in members if isinstance(members, list) else []:
                    if not isinstance(entry, dict):
                        continue
                    user_id = entry.get("user_id")
                    if not isinstance(user_id, int) or isinstance(user_id, bool):
                        continue
                    name = entry.get("card") or entry.get("nickname") or ""
                    people.append((str(user_id), name.strip() if isinstance(name, str) else ""))
            if identity is not None:
                people.append((identity.user_id, ""))
        except Exception:
            # A transport that cannot list members still opens the editor; the
            # list then offers only the sender.
            people = [(identity.user_id, "")] if identity is not None else []
        described = []
        for user_id, name in people:
            try:
                subject = subject_for_user(user_id)
            except Exception:
                continue
            label = name or user_id
            label = "".join(c for c in label if ord(c) >= 32 and ord(c) != 127).strip()
            described.append({"id": subject, "name": (label or user_id)[:16]})
        return described
    async def _open(self, bot, event, scope: Mapping) -> str:
        binding = await self._authorize(bot, event, "luckperms.editor")
        if binding is None:
            result = _execution.get().result
            return msg(format_fault(result.fault)) if result.fault else msg('permission_denied')
        owner, bot_id, contexts = binding
        # Copy caller data across await. The bridge/Java validate scope semantics.
        if not isinstance(scope, Mapping):
            return _finish("编辑范围无效；请使用 global、user 或 group 范围。", OperationResult("not_started", False, fault=Fault("arguments", _execution.get().phase, "command", reason="argument_invalid")))
        scope = deepcopy(dict(scope))
        try:
            _scope(scope)
        except (ValueError, TypeError):
            return _finish("编辑范围无效；请使用 global、user 或 group 范围。", OperationResult("not_started", False, fault=Fault("arguments", "open", "command", reason="argument_invalid")))
        async with self._lock:
            if self._closed:
                return _finish("编辑器服务未启用。", OperationResult("not_started", False, fault=Fault("not_initialized", _execution.get().phase, "command", reason="service_unavailable")))
            self._prune()
            key = (owner, bot_id)
            previous = self._sessions.get(self._current.get(key, ""))
            if previous is not None and previous.state == "applying":
                return _finish("当前会话正在应用，请等待结果后再打开编辑器。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_applying")))
            # Replacing a ready session frees its slot only AFTER successful open.
            if len(self._sessions) >= self.max_sessions:
                removable = next((sid for sid, s in self._sessions.items()
                                  if s.state in {"completed", "failed"}
                                  and self._current.get((s.owner, s.bot_id)) != sid), None)
                if removable is not None:
                    del self._sessions[removable]
                elif previous is None or previous.state == "applying":
                    return _finish("编辑会话数量已达上限，请稍后再试。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_limit")))
            try:
                _execution.get().result = OperationResult("unknown", True)
                data = await self.bridge.create_session(
                    owner, bot_id, contexts, scope,
                    known_permissions=tuple(info["key"] for info in NodeRegistry.list_all()),
                    context_hints=await self._context_hints(bot, event, bot_id, owner),
                    members=await self._display_members(bot, event, await self._identity_of(bot, event)))
                session_id = data["sessionId"]
                expiry = data["expiresAt"]
                if (not isinstance(session_id, str) or not _CODE.fullmatch(session_id)
                        or data["url"] != "https://luckperms.net/editor/" + session_id
                        or type(expiry) is not int or not time.time() < expiry <= 253402300799
                        or data["scope"] != scope or session_id in self._sessions
                        or type(data.get("realtime", False)) is not bool
                        or (data.get("realtime", False) and not callable(getattr(self.bridge, "events", None)))):
                    raise BridgeProtocolError("Invalid session response")
                try:
                    result = bridge_operation_result(data, "open")
                except (ValueError, TypeError, KeyError):
                    raise BridgeProtocolError("Invalid open result") from None
            except asyncio.CancelledError:
                raise
            except Exception as error:
                result = _failure(error, "open")
                notice = _rate_limited_notice(result)
                return _finish(notice if notice else msg('editor_failed') + " " + msg(format_fault(result.fault, result)), result)
            if previous is not None:
                previous.state = "failed"
                del self._sessions[previous.session_id]
            session = _Session(session_id, owner, bot_id, expiry, scope, realtime=data.get("realtime", False))
            self._sessions[session_id] = session
            self._current[key] = session_id
            if session.realtime:
                self._start_listener(key, session, bot, event, contexts)
            else:
                old_listener = self._listeners.pop(key, None)
                if old_listener is not None:
                    old_listener.cancel()
            _finish("", result)
            return ("编辑器链接仅供本次发起者使用，请勿转发。本消息回显于当前聊天。\n"
                    + data["url"] + ("\n实时模式：请等待当前聊天的验证码提示。确认这是你打开的页面后，使用 /lp trusteditor xxxx-xxxx。连接后在网页保存，结果回显于当前聊天。"
                                     if session.realtime else "\n完成编辑后使用 /lp applyedits <code>。"))

    async def _apply(self, bot, event, code: str, *, session_id: str | None = None,
                     force: bool = False) -> str:
        binding = await self._authorize(bot, event, "luckperms.applyedits")
        if binding is None:
            result = _execution.get().result
            return msg(format_fault(result.fault)) if result.fault else msg('permission_denied')
        if force:
            try:
                allowed = await permission_adapter.check_permission(bot, event, "luckperms.applyedits.force")
            except Exception:
                allowed = False
            if not allowed:
                return _finish(msg("editor_force_permission"),
                               OperationResult("rejected", False, fault=Fault("authorization", _execution.get().phase, "command")))
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            return _finish("编辑代码须为1至128位英文字母或数字；不要提交链接。", OperationResult("not_started", False, fault=Fault("arguments", _execution.get().phase, "command", reason="argument_invalid")))
        owner, bot_id, contexts = binding
        if force:
            # Escape hatch: the code is self-contained, so no local session is read
            # at all. Everything about the session (existence, age, state) is skipped.
            return await self._force_apply(bot, event, code, (owner, bot_id, contexts))
        async with self._lock:
            if self._closed:
                return _finish("编辑器服务未启用。", OperationResult("not_started", False, fault=Fault("not_initialized", _execution.get().phase, "command", reason="service_unavailable")))
            current_id = self._current.get((owner, bot_id))
            # Explicit IDs, if used by a caller, still cannot select another owner,
            # bot or superseded session. Chat normally supplies no session ID.
            if session_id is not None and session_id != current_id:
                return _finish("未找到你在此机器人上的当前编辑会话，请先打开编辑器。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_missing")))
            session = self._sessions.get(current_id or "")
            if session is None or session.owner != owner or session.bot_id != bot_id:
                return _finish("未找到你在此机器人上的当前编辑会话，请先打开编辑器。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_missing")))
            blocked = session.blocked_result
            if blocked is not None:
                return _finish(_rate_limited_notice(blocked) or msg('editor_' + blocked.outcome), blocked)
            if session.state == "unknown":
                return _finish(msg('editor_unknown'), OperationResult("unknown", True))
            if session.result is not None and session.result.outcome in {"rejected", "not_started"}:
                return _finish(_rate_limited_notice(session.result)
                               or (msg(format_fault(session.result.fault, session.result)) if session.result.fault else msg("editor_rejected")), session.result)
            if session.state == "applying":
                return _finish("当前会话正在应用。请等这次结果返回后再操作。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_applying")))
            if session.state != "ready":
                # --force covers exactly one gap: this side closed the session on a
                # browser event while the bridge still holds it ready, and no apply
                # was ever attempted. Uncertain or already successful writes stay
                # closed; replaying those is what the terminal states exist for.
                if force and session.state == "failed" and session.result is None:
                    session.state = "ready"
                elif session.result is not None:
                    return _finish("这个会话已经结束。请查询官方状态，然后重新打开编辑器。", session.result)
                else:
                    return _finish("会话已结束，本次编辑未应用；请重新打开编辑器。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_terminal")))
            if session.expires_at <= time.time() and not force:
                # With --force the bridge owns the authoritative expiry decision.
                session.state = "failed"
                return _finish("编辑会话已过期，请重新打开编辑器。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_expired")))
            session.state = "applying"
        try:
            async with session.lock:
                async with self._lock:
                    if (self._closed or self._current.get((owner, bot_id)) != session.session_id
                            or session.state != "applying"):
                        return _finish("会话已结束，本次编辑未应用；请重新打开编辑器。", OperationResult("not_started", False, fault=Fault("unavailable", _execution.get().phase, "command", reason="session_terminal")))
                try:
                    _execution.get().result = OperationResult("unknown", True)
                    data = await self.bridge.apply(session.session_id, code, owner, bot_id, contexts)
                    status = data.get("status")
                    new = bool(set(data) & {"outcome", "writeAttempted", "fault", "secondary"})
                    if (new and (type(data.get("sessionId")) is not str or data["sessionId"] != session.session_id)):
                        raise BridgeProtocolError("Invalid apply binding")
                    if (status not in {"applied", "no_changes", "partial", "unknown"}
                            or ("sessionId" in data and data.get("sessionId") != session.session_id)):
                        raise BridgeProtocolError("Invalid apply response")
                    try:
                        result = bridge_operation_result(data, "apply")
                    except (ValueError, TypeError, KeyError):
                        raise BridgeProtocolError("Invalid apply result") from None
                except asyncio.CancelledError:
                    session.state = "unknown"
                    session.result = OperationResult("unknown", True, fault=Fault("unavailable", "apply", "command"))
                    _execution.get().result = session.result
                    raise
                except Exception as error:
                    result = _failure(error, "apply")
                session.result = result
                session.state = "unknown" if result.outcome == "unknown" else "failed" if result.outcome in {"rejected", "not_started"} else "completed"
                if result.outcome == "unknown":
                    return _finish(_rate_limited_notice(result) or msg('editor_unknown'), result)
                if result.outcome == "partial":
                    return _finish(_rate_limited_notice(result) or msg('editor_partial'), result)
                if result.outcome != "completed":
                    return _finish(_rate_limited_notice(result)
                                   or (msg(format_fault(result.fault, result)) if result.fault else msg('editor_rejected')), result)
                if data.get("followupFailed") or any(f.phase == "followup" for f in result.secondary):
                    return _finish("变更已应用，但后续会话创建失败。请查询官方状态，然后重新打开编辑器。", result)
                # Concurrency is reported, never refused: say which holders moved.
                drift = _drift_notice(data)
                if status == "no_changes":
                    return _finish("没有需要应用的变更，会话已完成。" + drift, result)
                return _finish(msg('editor_applied') + drift, result)
        except asyncio.CancelledError:
            if _execution.get().result.outcome == "not_started" and session.state == "applying":
                session.state = "ready"
            raise

    async def _force_apply(self, bot, event, code: str, binding) -> str:
        """Apply a self-contained code without consulting any local session.

        The session may be closed, replaced, or gone entirely after a bridge
        restart. The bridge still enforces the apply permission, per-holder
        argument permissions, the reserved group and the read-back confirmation.
        """
        owner, bot_id, contexts = binding
        try:
            data = await self.bridge.apply(None, code, owner, bot_id, contexts, force=True)
            result = bridge_operation_result(data, "apply")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            result = _failure(error, "apply")
            return _finish(_rate_limited_notice(result)
                           or (msg(format_fault(result.fault, result)) if result.fault else msg("editor_rejected")), result)
        if result.outcome == "unknown":
            return _finish(_rate_limited_notice(result) or msg("editor_unknown"), result)
        if result.outcome == "partial":
            return _finish(_rate_limited_notice(result) or msg("editor_partial"), result)
        if result.outcome != "completed":
            return _finish(_rate_limited_notice(result)
                           or (msg(format_fault(result.fault, result)) if result.fault else msg("editor_rejected")), result)
        if data.get("status") == "no_changes":
            return _finish("没有需要应用的变更。", result)
        return _finish(msg("editor_applied"), result)

    async def close(self) -> None:
        """Stop accepting sessions and release the injected bridge transport."""
        async with self._lock:
            self._closed = True
            for session in self._sessions.values():
                if session.state == "applying":
                    session.state = "unknown"
                elif session.state == "ready":
                    session.state = "failed"
            listeners = tuple(self._listener_tasks)
            self._listeners.clear()
            for task in listeners:
                task.cancel()
        # Cancellation may require listener finally blocks; do not hold _lock.
        await asyncio.gather(*listeners, return_exceptions=True)
        try:
            await self.bridge.close()
        except Exception:
            report_fault(Fault("internal", "close", "lifecycle"))
            raise


_manager: EditorSessionManager | None = None


def get_editor_manager() -> EditorSessionManager | None:
    return _manager


def set_editor_manager(manager: EditorSessionManager | None) -> None:
    global _manager
    if manager is not None and not isinstance(manager, EditorSessionManager):
        raise TypeError("manager must be EditorSessionManager or None")
    _manager = manager
