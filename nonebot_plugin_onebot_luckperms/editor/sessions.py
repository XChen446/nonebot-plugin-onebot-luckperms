"""Process-local manual-code coordination; Java remains the final authority.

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
from .bridge import BridgeHTTPError

_CODE = re.compile(r"[A-Za-z0-9]{1,128}\Z", re.ASCII)
_DENIED = "无权执行此命令（官方权限检查拒绝或不可用）"
_UNKNOWN = "应用结果未知，可能已有变更；此会话禁止重试，请先查询官方状态。"


class EditorBridge(Protocol):
    async def create_session(self, owner: str, bot_id: str, contexts: ContextSet,
                             scope: Mapping, known_permissions=()) -> dict: ...
    async def apply(self, session_id: str, code: str, owner: str,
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
                        or data["scope"] != scope or session_id in self._sessions):
                    raise ValueError("invalid session response")
            except asyncio.CancelledError:
                raise
            except Exception:
                return msg('editor_failed')
            if previous is not None:
                previous.state = "failed"
                del self._sessions[previous.session_id]
            session = _Session(session_id, owner, bot_id, expiry, scope)
            self._sessions[session_id] = session
            self._current[key] = session_id
            return ("编辑器链接仅供本次发起者使用，请勿转发；本消息回显于当前聊天，并非私聊发送。\n"
                    + data["url"] + "\n完成编辑后使用 /lp applyedits <code>；仅支持现有用户/组，范围由服务端固定。")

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
        await self.bridge.close()


_manager: EditorSessionManager | None = None


def get_editor_manager() -> EditorSessionManager | None:
    return _manager


def set_editor_manager(manager: EditorSessionManager | None) -> None:
    global _manager
    if manager is not None and not isinstance(manager, EditorSessionManager):
        raise TypeError("manager must be EditorSessionManager or None")
    _manager = manager
