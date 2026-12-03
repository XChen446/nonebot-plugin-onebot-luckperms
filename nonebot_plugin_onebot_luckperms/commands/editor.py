"""Thin handlers, wired by the admin dispatcher and explicit bootstrap."""
from __future__ import annotations

from ..editor import EditorSessionManager


async def handle_editor(bot, event, matcher, manager: EditorSessionManager | None, scope) -> None:
    if manager is None:
        await matcher.send("编辑器服务未启用，请联系管理员配置桥接。")
        return
    result = await manager.open(bot, event, scope)
    # Sending fails independently of creation. Do not misreport a private send.
    await matcher.send(result)


async def handle_apply(bot, event, matcher, manager: EditorSessionManager | None, code: str) -> None:
    if manager is None:
        await matcher.send("编辑器服务未启用，请联系管理员配置桥接。")
        return
    result = await manager.apply(bot, event, code)
    # Do not catch a chat transport failure and claim the write did not happen.
    await matcher.send(result)
