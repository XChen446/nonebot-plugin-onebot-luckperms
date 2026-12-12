"""Thin handlers, wired by the admin dispatcher and explicit bootstrap."""
from __future__ import annotations

import re
from ..faults import Fault
from ..message import report_fault

from ..editor import EditorSessionManager


async def _send(matcher, text, manager=None):
    result = manager.get_result() if isinstance(manager, EditorSessionManager) else None
    try:
        await matcher.send(text)
    except BaseException:
        if result is not None:
            manager.record_delivery(result, False)
        else:
            try:
                report_fault(Fault("transport", "send", "message"))
            except Exception:
                pass  # Preserve the original send failure/cancellation.
        raise
    if result is not None:
        defer = getattr(matcher, "defer_delivery", None)
        if callable(defer):
            defer(manager, result)
        else:
            manager.record_delivery(result, True)


async def handle_editor(bot, event, matcher, manager: EditorSessionManager | None, scope) -> None:
    if manager is None:
        await _send(matcher, "编辑器服务未启用，请联系管理员配置桥接。")
        return
    result = await manager.open(bot, event, scope)
    # Sending fails independently of creation. Do not misreport a private send.
    await _send(matcher, result, manager)


async def handle_apply(bot, event, matcher, manager: EditorSessionManager | None, code: str,
                       *, force: bool = False) -> None:
    if manager is None:
        await _send(matcher, "编辑器服务未启用，请联系管理员配置桥接。")
        return
    result = await manager.apply(bot, event, code, force=force)
    # Do not catch a chat transport failure and claim the write did not happen.
    await _send(matcher, result, manager)


async def handle_trust(bot, event, matcher, manager: EditorSessionManager | None, nonce: str) -> None:
    """Typed nonce only; central and Java authorization remain authoritative."""
    if manager is None:
        await _send(matcher, "编辑器服务未启用，请联系管理员配置桥接。")
        return
    if not isinstance(nonce, str) or re.fullmatch(r"[0-9a-f]{4}-[0-9a-f]{4}", nonce, re.ASCII) is None:
        await _send(matcher, "信任验证码须为 xxxx-xxxx 格式，每个 x 为小写十六进制字符（0至9、a至f）；不要提交链接或命令。")
        return
    result = await manager.trust(bot, event, nonce)
    await _send(matcher, result, manager)
