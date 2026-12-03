"""原版 LuckPerms editor response 的纯、整批预检，不计算权限，不发送写请求。

调用方先验证官方响应信任、sessionId、主体/bot、期限、重放及大小限制；用
创建时的可信 EditorScope/EditorSnapshot 和应用前重新读取的完整 snapshot 调用
plan_editor_response。snapshot 仅含官方 NORMAL 直接节点，不含继承计算结果。
函数成功仅表示可交给 session 层逐一重新查 required_permissions；它不是授权，
也不是事务/锁。调用方须在写入边界再次保证版本一致，并报告部分完成/结果未知。

官方源码契约（NodeJsonSerializer / ContextSetJsonSerializer / WebEditorResponse）：
https://github.com/LuckPerms/LuckPerms/tree/master/common/src/main/java/me/lucko/luckperms/common
node 使用 key/value、可选 type/expiry/context。context 是对象，单值字符串或
多值字符串数组，不是 REST 的 [{key,value}]；全部值保留。type 虽被 Java
反序列化忽略，此边界仍按 key 校核，防止把特殊节点伪装成普通 permission。
第一阶段仅已有 user/group；不支持 track、rename、metadata、meta/prefix/suffix
差异及临时/false inheritance、weight、display 差异；未变特殊节点原样保留。
删除包含特殊节点的持有者保守拒绝。未知字段一律拒绝。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from uuid import UUID

from ..backend.models import ContextSet, PermissionNode

_RESERVED_GROUP = "_oblp_builtin_envsuperusers"
_SPECIAL = frozenset({"meta", "prefix", "suffix"})


class EditorPolicyError(ValueError):
    """整批拒绝，code 为稳定的机器可读类别；异常不包含远端原文或凭据。"""

    def __init__(self, code: str):
        self.code = code
        super().__init__(f"Editor preflight rejected: {code}")


def _reject(code: str) -> None:
    raise EditorPolicyError(code)


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        _reject("structure")
    return value


def _id(kind: str, value: object) -> str:
    value = _text(value)
    if kind == "user":
        try:
            if str(UUID(value)) != value:
                _reject("holder_id")
        except ValueError:
            _reject("holder_id")
    elif kind == "group":
        # Official group constraint: nonempty, <=36, no spaces; canonical lower case.
        if len(value) > 36 or " " in value or value.lower() != value:
            _reject("holder_id")
    else:
        _reject("unsupported_type")
    return value


def _array(value: object) -> list:
    if not isinstance(value, list):
        _reject("structure")
    return value


def _object(value: object, required: set[str], optional: set[str] = frozenset()) -> Mapping:
    if not isinstance(value, Mapping) or not required <= set(value) or set(value) - required - optional:
        _reject("structure")
    return value


def _node_key(key: str) -> tuple[str, str]:
    lower = key.lower()
    for marker, kind in (("group.", "inheritance"), ("weight.", "weight"),
                         ("displayname.", "display_name"), ("meta.", "meta"),
                         ("prefix.", "prefix"), ("suffix.", "suffix")):
        if lower.startswith(marker):
            tail = key[len(marker):]
            if not tail:
                _reject("node_key")
            if kind == "inheritance":
                return kind, marker + _id("group", tail.lower())
            if kind == "weight":
                if not re.fullmatch(r"[+-]?[0-9]+", tail):
                    _reject("node_key")
                weight = int(tail)
                if not -2147483648 <= weight <= 2147483647:
                    _reject("node_key")
                return kind, marker + str(weight)
            # Preserve unsupported special keys in snapshots, never apply them.
            return kind, marker + tail
    if key.startswith(("r=", "R=")):
        if len(key) == 2:
            _reject("node_key")
        return "regex_permission", "r=" + key[2:]
    return "permission", key


def _parse_node(raw: object) -> PermissionNode:
    raw = _object(raw, {"key", "value"}, {"type", "expiry", "context"})
    key = _text(raw["key"])
    kind, key = _node_key(key)
    if "type" in raw and raw["type"] != kind:
        _reject("node_type")
    if type(raw["value"]) is not bool:
        _reject("node_value")
    expiry = raw.get("expiry")
    if "expiry" in raw and (type(expiry) is not int or not 0 < expiry <= 31556889864403199):
        # Java Instant.MAX epoch second; null/zero are not serialized expiry.
        _reject("expiry")
    context = raw.get("context", {})
    if not isinstance(context, Mapping):
        _reject("contexts")
    pairs = []
    for k, values in context.items():
        if not isinstance(k, str) or not k or any(ord(c) < 32 or ord(c) == 127 for c in k):
            _reject("contexts")
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list) or not values:
            _reject("contexts")
        for v in values:
            if not isinstance(v, str) or not v or any(ord(c) < 32 or ord(c) == 127 for c in v):
                _reject("contexts")
            # Java silently drops server/world=global. Reject rather than create
            # a plan whose normalized nodes differ from the actual apply result.
            if not k.strip() or not v.strip() or (k.lower() in {"server", "world"} and v.lower() == "global"):
                _reject("contexts")
            pairs.append((k, v))
    # Official context keys AND values are case-insensitive and lowercased.
    contexts = ContextSet(tuple((k.lower(), v.lower()) for k, v in pairs))
    return PermissionNode(key, raw["value"], expiry, contexts, kind)


def _node_sort(node: PermissionNode) -> tuple:
    return (node.key, node.value, node.expiry or 0, tuple((p["key"], p["value"]) for p in node.contexts.to_pairs()))


def _nodes(raw: object) -> tuple[PermissionNode, ...]:
    nodes = tuple(_parse_node(n) for n in _array(raw))
    if len(set(nodes)) != len(nodes):
        _reject("duplicate_node")
    return tuple(sorted(nodes, key=_node_sort))


def _wire_node(node: PermissionNode) -> dict:
    raw = {"type": node.type, "key": node.key, "value": node.value}
    if node.expiry is not None:
        raw["expiry"] = node.expiry
    context = {}
    for pair in node.contexts.to_pairs():
        context.setdefault(pair["key"], []).append(pair["value"])
    if context:
        raw["context"] = context
    return raw


@dataclass(frozen=True)
class EditorScope:
    """会话创建时可信 allowed holder IDs；必须 canonical UUID/小写组名。

    iterable 被立即复制为 frozenset。不可由响应 payload 的 scope/holders 替换。
    不允许在此 scope 外创建新 holder，即使调用者具有全局 editor 权限。
    """

    allowed_users: frozenset[str] = frozenset()
    allowed_groups: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        for attr, kind in (("allowed_users", "user"), ("allowed_groups", "group")):
            values = getattr(self, attr)
            if isinstance(values, (str, bytes, Mapping)):
                _reject("scope")
            try:
                values = frozenset(_id(kind, v) for v in values)
            except TypeError:
                _reject("scope")
            object.__setattr__(self, attr, values)

    @property
    def holders(self) -> frozenset[tuple[str, str]]:
        return frozenset(("user", v) for v in self.allowed_users) | frozenset(("group", v) for v in self.allowed_groups)


@dataclass(frozen=True)
class HolderSnapshot:
    """完整 direct NORMAL nodes。请通过 EditorSnapshot.from_payload 构造。"""

    type: str
    id: str
    nodes: tuple[PermissionNode, ...]


@dataclass(frozen=True)
class EditorSnapshot:
    """不可变完整快照，scope 及 holders 精确一致（含未被编辑的 holder）。

    from_payload(scope, holders) 的 holders 是 [{type:user|group,id,nodes:[...]}]，
    节点为原版 editor 格式，不接受 REST node array。每个 scope holder 必须出现
    一次，即使 nodes=[]；缺失表示不可读取而不是空节点。current 必须用同一 scope。
    """

    scope: EditorScope
    holders: tuple[HolderSnapshot, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.scope, EditorScope):
            _reject("scope")
        try:
            holders = tuple(self.holders)
        except TypeError:
            _reject("snapshot")
        identities = []
        validated = []
        for h in holders:
            if not isinstance(h, HolderSnapshot):
                _reject("snapshot")
            identity = (h.type, _id(h.type, h.id))
            identities.append(identity)
            # Revalidate even manually constructed dataclasses; no trust in type hints.
            if not isinstance(h.nodes, tuple) or any(not isinstance(n, PermissionNode) for n in h.nodes):
                _reject("snapshot")
            nodes = _nodes([_wire_node(n) for n in h.nodes])
            if nodes != h.nodes:
                _reject("snapshot")
            validated.append(HolderSnapshot(*identity, nodes))
        if len(set(identities)) != len(identities) or frozenset(identities) != self.scope.holders:
            _reject("snapshot_scope")
        object.__setattr__(self, "holders", tuple(sorted(validated, key=lambda h: (h.type, h.id))))

    @classmethod
    def from_payload(cls, scope: EditorScope, holders: object) -> EditorSnapshot:
        result = []
        for raw in _array(holders):
            raw = _object(raw, {"type", "id", "nodes"})
            result.append(HolderSnapshot(raw["type"], _id(raw["type"], raw["id"]), _nodes(raw["nodes"])))
        return cls(scope, tuple(result))


@dataclass(frozen=True)
class HolderChange:
    type: str
    id: str
    before: tuple[PermissionNode, ...]
    after: tuple[PermissionNode, ...]
    added: tuple[PermissionNode, ...]
    removed: tuple[PermissionNode, ...]
    required_permissions: tuple[str, ...]


@dataclass(frozen=True)
class HolderDeletion:
    type: str
    id: str
    before: tuple[PermissionNode, ...]
    required_permissions: tuple[str, ...]


@dataclass(frozen=True)
class EditorPlan:
    """稳定、不可变、未授权计划；零差异不生成项。排序不依赖输入排列。

    required_permissions 是所有项 exact command nodes 的稳定去重列表。
    session 层另外检查 luckperms.applyedits 和会话主体权限，且必须整批授权后才写。
    to_payload() 只提供经规范化的原版 whole-holder response，返回新对象。
    不含 request scope/auth 信息；不能将这个结果当成官方签名响应。
    """

    session_id: str | None
    changes: tuple[HolderChange, ...]
    deletions: tuple[HolderDeletion, ...]

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return tuple(sorted({p for item in (*self.changes, *self.deletions) for p in item.required_permissions}))

    def to_payload(self) -> dict:
        payload = {"changes": [{"type": c.type, "id": c.id, "nodes": [_wire_node(n) for n in c.after]} for c in self.changes],
                   "userDeletions": [d.id for d in self.deletions if d.type == "user"],
                   "groupDeletions": [d.id for d in self.deletions if d.type == "group"], "trackDeletions": []}
        if self.session_id is not None:
            payload["sessionId"] = self.session_id
        return payload


def _protected(node: PermissionNode) -> bool:
    return node.key.lower() == "group." + _RESERVED_GROUP


def _supported_holder(nodes: tuple[PermissionNode, ...], kind: str) -> None:
    for n in nodes:
        if n.type in _SPECIAL:
            _reject("unsupported_meta")
        if n.type in {"inheritance", "weight", "display_name"}:
            if n.expiry is not None or not n.value:
                _reject("unsupported_special_value")
            if n.type in {"weight", "display_name"} and kind != "group":
                _reject("unsupported_type")


def _authorization(kind: str, node: PermissionNode, adding: bool) -> str:
    if node.type in {"permission", "regex_permission"}:
        action = "set" if adding else "unset"
        if node.expiry is not None:
            action += "temp"
        suffix = "permission." + action
    elif node.type == "inheritance":
        suffix = "parent." + ("add" if adding else "remove")
    elif node.type == "weight":
        suffix = "setweight"
    elif node.type == "display_name":
        suffix = "setdisplayname"
    else:
        _reject("unsupported_type")
    return f"luckperms.{kind}.{suffix}"


def plan_editor_response(payload: object, initial_snapshot: EditorSnapshot,
                         current_snapshot: EditorSnapshot, *, scope: EditorScope,
                         now: int) -> EditorPlan:
    """整批预检，失败仅抛 EditorPolicyError，不返回部分计划，不读取/写入后端。

    now 是可信当前 epoch seconds（由 session 层注入），新增临时权限必须未过期。
    initial/current 都须覆盖全部 scope，任何完整节点差异（value/context/expiry 等）
    都拒绝冲突，不做自动三方合并。保留组本身的差异/删除、任意持有者指向保留组
    的继承差异/删除均拒绝；允许 unchanged 保留继承下的普通权限编辑。
    删除带特殊 meta 或受管继承的 user/group 也拒绝，避免绕过节点保护。
    返回的需求仅映射 commands/admin.py exact node，不在此检查 true/false/通配符。
    """
    if not isinstance(scope, EditorScope):
        _reject("scope")
    if type(now) is not int or now < 0:
        _reject("expiry")
    for snapshot in (initial_snapshot, current_snapshot):
        if not isinstance(snapshot, EditorSnapshot) or snapshot.scope != scope:
            _reject("snapshot_scope")
    if initial_snapshot != current_snapshot:
        _reject("conflict")
    payload = _object(payload, set(), {"sessionId", "changes", "userDeletions", "groupDeletions", "trackDeletions"})
    session_id = _text(payload["sessionId"]) if "sessionId" in payload else None
    if _array(payload.get("trackDeletions", [])):
        _reject("unsupported_track")
    before_map = {(h.type, h.id): h.nodes for h in initial_snapshot.holders}
    seen = set()
    changes = []
    deletions = []
    for raw in _array(payload.get("changes", [])):
        raw = _object(raw, {"type", "id", "nodes"})
        kind = raw["type"]
        identity = (kind, _id(kind, raw["id"]))
        if identity not in scope.holders:
            _reject("scope")
        if identity in seen:
            _reject("duplicate_holder")
        seen.add(identity)
        before, after = before_map[identity], _nodes(raw["nodes"])
        removed = tuple(n for n in before if n not in after)
        added = tuple(n for n in after if n not in before)
        if identity == ("group", _RESERVED_GROUP) and (removed or added):
            _reject("protected")
        if any(_protected(n) for n in (*removed, *added)):
            _reject("protected")
        if not removed and not added:
            continue
        # Whole-holder wire data retains untouched meta/special nodes exactly;
        # authorize and validate only actual differences. Deletion below still
        # validates every removed node, so it cannot bypass special-node policy.
        _supported_holder(removed, kind)
        _supported_holder(added, kind)
        if any(n.expiry is not None and n.expiry <= now for n in added):
            _reject("expiry")
        permissions = tuple(sorted({_authorization(kind, n, False) for n in removed} |
                                   {_authorization(kind, n, True) for n in added}))
        changes.append(HolderChange(*identity, before, after, added, removed, permissions))
    for field, kind in (("userDeletions", "user"), ("groupDeletions", "group")):
        for value in _array(payload.get(field, [])):
            identity = (kind, _id(kind, value))
            if identity not in scope.holders:
                _reject("scope")
            if identity in seen:
                _reject("duplicate_holder")
            seen.add(identity)
            before = before_map[identity]
            if identity == ("group", _RESERVED_GROUP) or any(_protected(n) for n in before):
                _reject("protected")
            _supported_holder(before, kind)
            deletions.append(HolderDeletion(*identity, before, (f"luckperms.{kind}.delete",)))
    return EditorPlan(session_id, tuple(sorted(changes, key=lambda c: (c.type, c.id))),
                      tuple(sorted(deletions, key=lambda d: (d.type, d.id))))
