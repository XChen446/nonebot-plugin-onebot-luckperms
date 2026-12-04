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
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from ..adapter import context as context_adapter
from ..adapter import permission as permission_adapter
from ..adapter.identity import subject_uuid
from ..backend.models import ContextSet
from ..core.registry import NodeRegistry
from ..message import msg
from .bridge import BridgeHTTPError, _NONCE, validate_events

_CODE = re.compile(r"[A-Za-z0-9]{1,128}\Z", re.ASCII)
_DENIED = "无权执行此命令（官方权限检查拒绝或不可用）"
_UNKNOWN = "应用结果未知，可能已有变更；此会话禁止重试，请先查询官方状态。"


class EditorBridge(Protocol):
    async def create_session(self, owner: str, bot_id: str, contexts: ContextSet,
                             scope: Mapping, known_permissions=()) -> dict: ...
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
    replay_blocked: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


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

    async def _authorize(self, bot, event, permission: str):
        try:
            if not await permission_adapter.check_permission(bot, event, permission):
                return None
            ctx = context_adapter.get_context()
            if (ctx is None or ctx.query_options.mode != "contextual"
                    or ctx.matched_node != permission):
                return None
            owner = str(UUID(ctx.subject_id))
            # Consume the identity from THIS check, not an event ID or cached UUID.
            if owner != ctx.subject_id or subject_uuid(ctx.identity) != owner:
                return None
            bot_id = str(bot.self_id)
            if not bot_id or not isinstance(ctx.query_options.contexts, ContextSet):
                return None
            return owner, bot_id, ctx.query_options.contexts
        except asyncio.CancelledError:
            raise
        except Exception:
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
        task.add_done_callback(self._listener_tasks.discard)

    async def _send(self, bot, event, text: str) -> None:
        try:
            await bot.send(event, text)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Chat delivery does not alter an authorized/persisted apply result.
            pass

    async def _listen(self, key, session, bot, event, contexts) -> None:
        task = asyncio.current_task()
        try:
            while True:
                await asyncio.sleep(self._poll_interval)
                binding = await self._authorize(bot, event, "luckperms.editor")
                if binding is None or binding[:2] != key:
                    await self._send(bot, event, "编辑器实时监听已停止：当前官方权限检查拒绝或不可用。")
                    return
                async with session.lock:
                    async with self._lock:
                        if (self._closed or self._listeners.get(key) is not task
                                or self._current.get(key) != session.session_id):
                            return
                        if session.expires_at <= time.time():
                            session.state = "failed"
                            return
                        if session.state in {"unknown", "failed"} or session.replay_blocked:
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
                        for item in data["events"]:
                            kind = item["type"]
                            if kind == "trust_required":
                                browser = item.get("browser", "")
                                hint = f"（浏览器：{browser}）" if browser else ""
                                messages.append("编辑器请求连接" + hint + "。仅在确认这是你打开的页面后，在当前聊天发送 /lp trusteditor " + item["nonce"] + "；请勿转发验证码。")
                            elif kind == "connected":
                                messages.append("编辑器已通过官方信任连接；网页保存结果将在当前聊天回显，并非私聊发送。")
                            elif kind == "applied":
                                if not terminal:
                                    session.state = "completed"
                                messages.append(msg('editor_applied'))
                            elif kind == "partial":
                                session.state = "completed"
                                terminal = True
                                messages.append(msg('editor_partial'))
                            elif kind == "unknown":
                                session.state = "unknown"
                                terminal = True
                                messages.append(msg('editor_unknown'))
                            elif kind in {"rejected", "closed"}:
                                session.state = "failed"
                                terminal = True
                                messages.append("编辑器会话已关闭或请求被拒绝；请重新打开编辑器。")
                            elif kind == "followup_failed":
                                session.state = "completed"
                                terminal = True
                                messages.append("变更已应用，但后续编辑会话创建失败；请查询官方状态后重新打开，不要重复应用。")
                        if current != requested_id:
                            if terminal or current in self._sessions:
                                raise ValueError("invalid editor followup")
                            del self._sessions[requested_id]
                            session = _Session(current, key[0], key[1], data["expiresAt"],
                                               session.scope, realtime=True, generation=session.generation + 1)
                            self._sessions[current] = session
                            self._current[key] = current
                    for text in messages:
                        await self._send(bot, event, text)
                    if terminal:
                        return
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never expose raw bridge errors, nonce, tokens or payloads.
            async with self._lock:
                if self._listeners.get(key) is task and self._current.get(key) == session.session_id:
                    if session.state == "ready":
                        session.state = "failed"
            await self._send(bot, event, "编辑器实时监听已停止；请查询官方状态后重新打开，勿重复应用未知变更。")
        finally:
            if self._listeners.get(key) is task:
                self._listeners.pop(key, None)

    async def trust(self, bot, event, nonce: str) -> str:
        binding = await self._authorize(bot, event, "luckperms.trusteditor")
        if binding is None:
            return msg('permission_denied')
        if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            return "信任验证码须为 xxxx-xxxx 格式，每个 x 为小写十六进制字符（0至9、a至f）；不要提交链接。"
        owner, bot_id, contexts = binding
        key = (owner, bot_id)
        async with self._lock:
            session = self._sessions.get(self._current.get(key, ""))
            if self._closed:
                return "编辑器服务未启用。"
            if session is None or not session.realtime:
                return "未找到你在此机器人上的实时编辑会话，请先打开编辑器。"
        async with session.lock:
            async with self._lock:
                if (self._closed or self._current.get(key) != session.session_id
                        or session.state != "ready" or session.expires_at <= time.time()):
                    return "此编辑会话已结束或过期，请重新打开编辑器。"
            try:
                data = await self.bridge.trust(session.session_id, nonce, owner, bot_id, contexts)
                if data.get("sessionId") != session.session_id or data.get("status") not in {"trusted", "rejected"}:
                    raise ValueError("invalid trust response")
            except asyncio.CancelledError:
                raise
            except Exception:
                return "编辑器信任请求失败或被拒绝；请确认当前页面及验证码，不要转发验证码。"
            if data["status"] == "rejected":
                return "编辑器信任请求被拒绝；请确认当前页面及验证码。"
            return "编辑器信任已由官方确认；请等待页面连接后保存。"

    async def open(self, bot, event, scope: Mapping) -> str:
        binding = await self._authorize(bot, event, "luckperms.editor")
        if binding is None:
            return msg('permission_denied')
        owner, bot_id, contexts = binding
        # Copy caller data across await. The bridge/Java validate scope semantics.
        if not isinstance(scope, Mapping):
            return "编辑范围无效；请使用 global、user 或 group 范围。"
        scope = deepcopy(dict(scope))
        async with self._lock:
            if self._closed:
                return "编辑器服务未启用。"
            self._prune()
            key = (owner, bot_id)
            previous = self._sessions.get(self._current.get(key, ""))
            if previous is not None and previous.state == "applying":
                return "当前会话正在应用，请等待结果后再打开编辑器。"
            # Replacing a ready session frees its slot only AFTER successful open.
            if len(self._sessions) >= self.max_sessions:
                removable = next((sid for sid, s in self._sessions.items()
                                  if s.state in {"completed", "failed"}
                                  and self._current.get((s.owner, s.bot_id)) != sid), None)
                if removable is not None:
                    del self._sessions[removable]
                elif previous is None or previous.state == "applying":
                    return "编辑会话数量已达上限，请稍后再试。"
            try:
                data = await self.bridge.create_session(
                    owner, bot_id, contexts, scope,
                    known_permissions=tuple(info["key"] for info in NodeRegistry.list_all()))
                session_id = data["sessionId"]
                expiry = data["expiresAt"]
                if (not isinstance(session_id, str) or not _CODE.fullmatch(session_id)
                        or data["url"] != "https://luckperms.net/editor/" + session_id
                        or type(expiry) is not int or not time.time() < expiry <= 253402300799
                        or data["scope"] != scope or session_id in self._sessions
                        or type(data.get("realtime", False)) is not bool
                        or (data.get("realtime", False) and not callable(getattr(self.bridge, "events", None)))):
                    raise ValueError("invalid session response")
            except asyncio.CancelledError:
                raise
            except Exception:
                return msg('editor_failed')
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
            return ("编辑器链接仅供本次发起者使用，请勿转发；本消息回显于当前聊天，并非私聊发送。\n"
                    + data["url"] + ("\n实时模式：请等待当前聊天的验证码提示，确认本人页面后使用 /lp trusteditor xxxx-xxxx；连接后在网页保存，结果回显于当前聊天。"
                                     if session.realtime else "\n完成编辑后使用 /lp applyedits <code>；仅支持现有用户/组，范围由服务端固定。"))

    async def apply(self, bot, event, code: str, *, session_id: str | None = None) -> str:
        binding = await self._authorize(bot, event, "luckperms.applyedits")
        if binding is None:
            return msg('permission_denied')
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            return "编辑代码须为1至128位英文字母或数字；不要提交链接。"
        owner, bot_id, contexts = binding
        async with self._lock:
            if self._closed:
                return "编辑器服务未启用。"
            current_id = self._current.get((owner, bot_id))
            # Explicit IDs, if used by a caller, still cannot select another owner,
            # bot or superseded session. Chat normally supplies no session ID.
            if session_id is not None and session_id != current_id:
                return "未找到你在此机器人上的当前编辑会话，请先打开编辑器。"
            session = self._sessions.get(current_id or "")
            if session is None or session.owner != owner or session.bot_id != bot_id:
                return "未找到你在此机器人上的当前编辑会话，请先打开编辑器。"
            if session.state == "unknown":
                return msg('editor_unknown')
            if session.state == "applying":
                return "当前会话正在应用，请勿重复提交。"
            if session.state != "ready":
                return "此会话已结束，不能重复应用；请重新打开编辑器。"
            if session.expires_at <= time.time():
                session.state = "failed"
                return "编辑会话已过期，请重新打开编辑器。"
            session.state = "applying"
        async with session.lock:
            async with self._lock:
                if (self._closed or self._current.get((owner, bot_id)) != session.session_id
                        or session.state != "applying"):
                    return "此会话已结束，不能重复应用；请重新打开编辑器。"
            try:
                # From this boundary onward cancellation/transport failure is
                # ambiguous: the request may already have reached Java.
                data = await self.bridge.apply(session.session_id, code, owner, bot_id, contexts)
                status = data.get("status")
                if (status not in {"applied", "no_changes", "partial", "unknown"}
                        or data.get("sessionId") != session.session_id):
                    raise ValueError("invalid apply response")
            except asyncio.CancelledError:
                session.state = "unknown"
                raise
            except BridgeHTTPError as exc:
                # Only documented preflight rejections guarantee no application.
                if exc.status in {400, 401, 403, 404, 409, 410, 413}:
                    session.state = "failed"
                    return msg('editor_rejected')
                session.state = "unknown"
                return msg('editor_unknown')
            except Exception:
                session.state = "unknown"
                return msg('editor_unknown')
            if status == "unknown":
                session.state = "unknown"
                return msg('editor_unknown')
            if status == "partial":
                session.state = "completed"
                session.replay_blocked = True
                return msg('editor_partial')
            session.state = "completed"
            if status == "no_changes":
                return "没有需要应用的变更，会话已完成。"
            return msg('editor_applied')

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
        await self.bridge.close()


_manager: EditorSessionManager | None = None


def get_editor_manager() -> EditorSessionManager | None:
    return _manager


def set_editor_manager(manager: EditorSessionManager | None) -> None:
    global _manager
    if manager is not None and not isinstance(manager, EditorSessionManager):
        raise TypeError("manager must be EditorSessionManager or None")
    _manager = manager
