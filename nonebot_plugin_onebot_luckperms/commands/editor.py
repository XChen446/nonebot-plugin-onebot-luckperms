"""Thin handlers, wired by the admin dispatcher and explicit bootstrap."""
from __future__ import annotations

import re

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


async def handle_trust(bot, event, matcher, manager: EditorSessionManager | None, nonce: str) -> None:
    """Typed nonce only; central and Java authorization remain authoritative."""
    if manager is None:
        await matcher.send("编辑器服务未启用，请联系管理员配置桥接。")
        return
    if not isinstance(nonce, str) or re.fullmatch(r"[0-9a-f]{4}-[0-9a-f]{4}", nonce, re.ASCII) is None:
        await matcher.send("信任验证码须为 xxxx-xxxx 格式，每个 x 为小写十六进制字符（0至9、a至f）；不要提交链接或命令。")
        return
    result = await manager.trust(bot, event, nonce)
    await matcher.send(result)
