"""Configurable chat messages; no permission checks or backend side effects.

Legacy keys remain loadable for existing custom YAML. Keys for removed operations
(user/group clone, group rename, primary group) are inactive compatibility entries:
retaining their text does not enable those commands. Legacy editor_apply_ok and
editor failure keys are also compatibility-only; use the explicit editor outcomes.
Never pass remote responses as usage/target. Only locally generated usage and
validated identifiers belong in display parameters; credentials/errors are redacted.
"""
from __future__ import annotations

import asyncio
import re
from string import Formatter
from urllib.parse import urlsplit
from pathlib import Path
from typing import Dict, Optional
import yaml

from nonebot.log import logger
from .faults import Fault, OperationResult

_DEFAULT_MESSAGES: Dict[str, str] = {
    "deny": "Permission denied. You do not have the required permission node.",
    "deny_hint": "You can ask the bot administrator to grant you the required permission.",
    "data_reloaded": "Data reloaded.",
    "unknown_command": "Unknown command: {cmd}. Use /lp help",
    "not_initialized": "OBLP not initialized.",
    "user_not_found": "User {user_id} not found.",
    "user_created": "User {user_id} created.",
    "user_deleted": "User {user_id} deleted.",
    "user_cloned": "User {user_id} cloned to {target}.",
    "user_cleared": "User {user_id} permissions cleared.",
    "user_promoted": "User {user_id} promoted to {track}.",
    "user_demoted": "User {user_id} demoted from {track}.",
    "perm_set": "{entity}: {action} {node}",
    "perm_set_context": "{entity}: {action} {node} (ctx: {context})",
    "perm_temp": "{entity}: temp {action} {node} ({duration})",
    "perm_removed": "{entity}: removed {node}",
    "perm_cleared": "{entity}: permissions cleared",
    "perm_no_nodes": "No permission nodes.",
    "perm_check_result": "{entity} check {node}: {result}",
    "perm_check_allow": "ALLOW",
    "perm_check_deny": "DENY",
    "group_not_found": "Group {name} not found.",
    "group_created": "Group {name} created (weight={weight}).",
    "group_deleted": "Group {name} deleted.",
    "group_already_exists": "Group {name} already exists.",
    "group_renamed": "Group {name} renamed to {new_name}.",
    "group_cloned": "Group {name} cloned to {new_name}.",
    "group_weight_set": "Group {name} weight set to {weight}.",
    "group_displayname_set": "Group {name} display name set to {display_name}.",
    "group_cleared": "Group {name} permissions cleared.",
    "group_no_members": "No members in group {name}.",
    "parent_added": "Added parent {parent} to {entity}.",
    "parent_removed": "Removed parent {parent} from {entity}.",
    "parent_cleared": "{entity}: parents cleared",
    "parent_no_parents": "{entity} has no parents.",
    "primary_group_set": "User {entity} primary group set to {group}.",
    "permission_denied": "你没有执行此命令的权限，请联系管理员。",
    "backend_unavailable": "官方后端暂不可用，请稍后查询或联系管理员。",
    "backend_auth_failed": "后端鉴权失败，不是用户权限拒绝。管理员检查后端凭据和授权。",
    "backend_rejected": "官方后端拒绝了请求，请检查参数或联系管理员；未自动重试。",
    "target_not_found": "目标不存在，请检查用户、组或轨道标识。",
    "invalid_arguments": "参数无效。用法：{usage}",
    "write_unknown": "写入结果未知，可能已生效。查询官方状态，勿重复提交。系统未自动重试或回滚。",
    "delivery_failed": "操作结果已记录，消息送达失败。查询状态，禁止重复提交。",
    "operation_completed": "操作已确认完成。",
    "operation_partial": "操作部分完成。查询官方状态，勿重复提交。系统未自动重试或回滚。",
    "fault_identity": "身份解析失败，请检查身份绑定或联系管理员。",
    "fault_context": "权限上下文不可用，请联系管理员。",
    "fault_configuration": "配置不可用，请管理员检查配置。",
    "fault_filesystem": "本地文件操作失败，请联系管理员。",
    "fault_integrity": "制品校验失败，未使用未验证制品。",
    "fault_compatibility": "版本兼容检查失败，请联系管理员。",
    "fault_internal": "内部操作失败，请联系管理员。",
    "editor_unconfigured": "编辑器桥未配置或不可用，请联系管理员配置官方 Java 编辑扩展。",
    "editor_opened": "Web 编辑器已开启：{url}\n保存后请手动使用 /lp applyedits <应用码>；不会实时自动应用。",
    "editor_manual": "保存编辑后，请手动使用 /lp applyedits <应用码>；不会实时自动应用。",
    "editor_applied": "编辑已应用；请查询官方状态确认，未承诺跨实体事务。",
    "editor_partial": "编辑仅部分应用；请查询官方状态，勿重复提交。未自动重试或回滚。",
    "editor_unknown": "编辑应用结果未知，部分或全部写入可能已生效；请查询官方状态，勿重复提交。未自动重试或回滚。",
    "editor_rejected": "编辑请求已拒绝；请检查会话、应用码及编辑范围，或联系管理员。",
    "editor_failed": "编辑器启动失败，请联系管理员。",
    "editor_apply_ok": "编辑已应用；请查询官方状态确认。",
    "editor_apply_failed": "编辑应用失败或结果未知；请查询官方状态，勿重复提交。",
}

_messages: Dict[str, str] = {}
_loaded_path: Optional[Path] = None


async def load_messages(path: Optional[str] = None):
    global _messages, _loaded_path
    _messages = dict(_DEFAULT_MESSAGES)
    _loaded_path = None

    if not path:
        return

    p = Path(path)

    try:
        exists = await asyncio.to_thread(p.exists)
        if not exists:
            await _export_defaults(str(p))
            logger.info("Default message file created")
            return
        raw = await asyncio.to_thread(_read_file, p)
        if not raw.strip():
            logger.warning("Message file is empty; using defaults")
            return
        custom = yaml.safe_load(raw) or {}
        if not isinstance(custom, dict):
            report_fault(Fault("configuration", "message_load", "message"))
            return
        for k, v in custom.items():
            if k in _messages and isinstance(v, str):
                _messages[k] = v
        _loaded_path = p
        logger.info("Message templates loaded")
    except yaml.YAMLError:
        report_fault(Fault("configuration", "message_load", "message"))
    except Exception:
        report_fault(Fault("filesystem", "message_load", "message"))


def _read_file(p: Path) -> str:
    with open(p, "r", encoding="utf-8") as f:
        return f.read()


_REDACTED = "[已隐藏]"
_SENSITIVE_PARTS = (
    "token", "secret", "password", "authorization", "credential", "apikey",
    "bridgekey", "restkey", "error", "exception", "response", "remote", "code",
)
_SECRET_TEXT = re.compile(
    r"(?i)\bBearer\s+[^\s,;]+|"
    r"\b(?:[\w-]*(?:token|secret|password|api[_-]?key|authorization|credential)[\w-]*)"
    r"\s*[:=]\s*[^\s&;,]+"
)
_URL_TEXT = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


def _safe_url(match: re.Match) -> str:
    # Editor session URLs are deliberately displayable, but URL credentials and
    # secret query parameters are not. Do not reinterpret remote error bodies.
    value = match.group(0)
    try:
        parsed = urlsplit(value)
        if parsed.username is not None or parsed.password is not None:
            return _REDACTED
    except ValueError:
        return _REDACTED
    return _SECRET_TEXT.sub(_REDACTED, value)


def _safe_parameter(name: str, value: object) -> object:
    normalized = re.sub(r"[^a-z0-9]", "", name.lower())
    if any(part in normalized for part in _SENSITIVE_PARTS):
        return _REDACTED
    # Never invoke an exception's or arbitrary remote object's __str__/__format__.
    if type(value) not in (str, int, float, bool, type(None)):
        return _REDACTED
    if isinstance(value, str):
        value = _URL_TEXT.sub(_safe_url, value)
        value = _SECRET_TEXT.sub(_REDACTED, value)
        return "".join(c for c in value if ord(c) >= 32 or c in "\n\t")[:4096]
    return value


class _SafeFormatter(Formatter):
    def get_field(self, field_name, args, kwargs):
        # Templates may use simple named parameters only. Traversal could expose
        # object attributes, mapping secrets or exception internals.
        if not field_name.isidentifier():
            return _REDACTED, field_name
        return super().get_field(field_name, args, kwargs)


def msg(key: str, **kwargs) -> str:
    """Format a configured template with safe, simple named parameters.

    Missing parameters retain the entire original template (legacy behavior).
    error/remote-error/credential/application-code parameters are never echoed,
    even in custom legacy templates. Use usage only for locally produced help.
    """
    template = _messages.get(key, _DEFAULT_MESSAGES.get(key, key))
    template = _SECRET_TEXT.sub(_REDACTED, _URL_TEXT.sub(_safe_url, template))
    if kwargs:
        try:
            safe = {name: _safe_parameter(name, value) for name, value in kwargs.items()}
            return _SafeFormatter().vformat(template, (), safe)
        except (KeyError, ValueError, IndexError, TypeError):
            logger.warning("Message template has missing or invalid placeholders; using template")
            return template
    return template


def format_backend_error(error: Exception, operation_is_write: bool = False,
                         target: object = None) -> str:
    """Return a message KEY without formatting/logging exceptions or remote data.

    Pass target only for an entity lookup (GET), never for health/list/route 404.
    It is a classification hint and is not rendered. Explicit HTTP 401/403 mean
    backend credentials/authorization, never chat-user permission_denied. A write
    with transport/protocol/5xx failure has an unknown outcome, not a safe retry.
    CommandUsageError is intentionally not classified here: the command layer
    supplies locally generated usage to msg('invalid_arguments', usage=...).
    """
    # Both BackendHTTPError and BridgeHTTPError expose a numeric status. No
    # dependency on transport implementation or remote exception text is needed.
    from .backend.models import BackendError
    from .editor.bridge import BridgeError
    if isinstance(error, BridgeError):
        result = getattr(error, "result", None)
        if result is not None:
            return format_fault(error.fault, result)
        fault = error.fault or Fault("http", "read", "bridge", status=getattr(error, "status", None))
        if operation_is_write:
            return format_fault(fault, OperationResult("unknown", True, fault=fault))
        return format_fault(fault)
    status = error.status if isinstance(error, BackendError) and hasattr(error, "status") else None
    if type(status) is int:
        if status in (401, 403):
            return "backend_auth_failed"
        if status == 404 and not operation_is_write and target is not None:
            return "target_not_found"
        if 400 <= status < 500 and status not in (408, 429):
            return "backend_rejected" if operation_is_write or status != 404 else "backend_unavailable"
    return "write_unknown" if operation_is_write else "backend_unavailable"


async def _export_defaults(path: str):
    """Write default messages to a YAML file as a template for users."""
    p = Path(path)
    await asyncio.to_thread(p.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(_write_yaml, p, _DEFAULT_MESSAGES)
    logger.info("Default message template exported")


def _write_yaml(p: Path, data: dict):
    with open(p, "w", encoding="utf-8") as f:
        yaml.dump(
            data,
            f, allow_unicode=True, default_flow_style=False, sort_keys=False,
        )


def format_fault(fault: Fault, result: OperationResult | None = None) -> str:
    """Map controlled facts; result evidence outranks the failure category."""
    if not isinstance(fault, Fault) or (result is not None and not isinstance(result, OperationResult)):
        raise TypeError("Expected a safe fault/result")
    if result is not None:
        if result.outcome == "completed":
            return "delivery_failed" if result.delivery == "failed" else "operation_completed"
        if result.outcome == "partial":
            return "editor_partial" if fault.source == "bridge" else "operation_partial"
        if result.outcome == "unknown":
            return "editor_unknown" if fault.source == "bridge" else "write_unknown"
    if fault.phase == "send":
        return "delivery_failed"
    if fault.category == "backend_auth":
        return "backend_auth_failed"
    if fault.category == "authorization":
        return "editor_rejected" if fault.source == "bridge" else "permission_denied"
    if fault.category == "not_initialized":
        return "not_initialized"
    if fault.category == "arguments":
        return "invalid_arguments"
    if fault.category in ("identity", "context", "configuration", "filesystem", "integrity", "compatibility", "internal"):
        return "fault_" + fault.category
    if fault.category == "http" and fault.status is not None and 400 <= fault.status < 500 and fault.status not in (408, 429):
        return "editor_rejected" if fault.source == "bridge" else "backend_rejected"
    return "backend_unavailable"


def report_fault(fault: Fault, result: OperationResult | None = None) -> None:
    """Emit only validated scalar tokens, not exception text, paths or payloads."""
    if not isinstance(fault, Fault) or (result is not None and not isinstance(result, OperationResult)):
        raise TypeError("Expected a safe fault/result")
    # A fixed field layout avoids arbitrary mapping/object formatting by loggers.
    try:
        logger.warning("OBLP fault category={} phase={} source={} status={} code={} attempts={} requests={} retry_after={} outcome={} write_attempted={} delivery={}",
                       fault.category, fault.phase, fault.source, fault.status, fault.code,
                       fault.attempts, fault.requests, fault.retry_after, result.outcome if result else None,
                       result.write_attempted if result else None, result.delivery if result else None)
    except Exception:
        # Diagnostics cannot replace a source fault or confirmed business result.
        # Do not recursively report a broken sink. Cancellation still propagates.
        pass
