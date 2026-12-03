"""原版 editor 整批策略：仅纯规划，不模拟官方权限判定/写入。"""
from copy import deepcopy
from dataclasses import FrozenInstanceError

import pytest

from nonebot_plugin_onebot_luckperms.editor.policy import (
    EditorPolicyError, EditorScope, EditorSnapshot, HolderSnapshot,
    plan_editor_response,
)

USER = "00000000-0000-0000-0000-000000000042"
OTHER = "00000000-0000-0000-0000-000000000043"
RESERVED = "_oblp_builtin_envsuperusers"
NOW = 1000


def node(key="example.read", value=True, **kwargs):
    return {"key": key, "value": value, **kwargs}


def holder(kind="user", id=USER, nodes=None):
    return {"type": kind, "id": id, "nodes": [] if nodes is None else nodes}


def snapshot(holders):
    scope = EditorScope(frozenset(h["id"] for h in holders if h["type"] == "user"),
                        frozenset(h["id"] for h in holders if h["type"] == "group"))
    return scope, EditorSnapshot.from_payload(scope, holders)


def plan(payload, holders=None, current=None):
    scope, initial = snapshot(holders or [holder()])
    current_snapshot = initial if current is None else EditorSnapshot.from_payload(scope, current)
    return plan_editor_response(payload, initial, current_snapshot, scope=scope, now=NOW)


def rejected(payload, code, holders=None, current=None):
    with pytest.raises(EditorPolicyError) as exc:
        plan(payload, holders, current)
    assert exc.value.code == code


def test_deny_permission_value_is_preserved_and_requires_exact_set_not_local_auth():
    result = plan({"sessionId": "official-session", "changes": [holder(nodes=[node(value=False)])]})
    assert result.changes[0].added[0].value is False
    assert result.required_permissions == ("luckperms.user.permission.set",)
    assert result.to_payload()["changes"][0]["nodes"][0]["value"] is False
    assert result.session_id == "official-session"


def test_permanent_bool_replace_needs_both_unset_and_set():
    result = plan({"changes": [holder(nodes=[node(value=False)])]}, [holder(nodes=[node()])])
    change = result.changes[0]
    assert change.removed[0].value is True and change.added[0].value is False
    assert change.required_permissions == ("luckperms.user.permission.set", "luckperms.user.permission.unset")


def test_temp_replace_expiry_and_context_need_all_exact_permissions():
    before = [node(), node(value=False, expiry=2000, context={"server": ["b", "a"]})]
    after = [node(value=False), node(expiry=3000, context={"server": ["a", "b"]})]
    result = plan({"changes": [holder(nodes=after)]}, [holder(nodes=before)])
    assert result.required_permissions == (
        "luckperms.user.permission.set", "luckperms.user.permission.settemp",
        "luckperms.user.permission.unset", "luckperms.user.permission.unsettemp")
    assert result.changes[0].added[1].expiry == 3000
    assert {n.expiry for n in result.changes[0].removed} == {None, 2000}


def test_editor_object_context_preserves_multivalue_and_scalar():
    n = node(context={"SERVER": ["B", "A"], "world": "Earth", "group_id": ["1", "2"]})
    result = plan({"changes": [holder(nodes=[n])]})
    context = result.changes[0].added[0].contexts
    assert context.to_pairs() == [
        {"key": "group_id", "value": "1"}, {"key": "group_id", "value": "2"},
        {"key": "server", "value": "a"}, {"key": "server", "value": "b"},
        {"key": "world", "value": "earth"}]
    with pytest.raises(ValueError):
        context.to_dict()
    assert result.to_payload()["changes"][0]["nodes"][0]["context"]["server"] == ["a", "b"]


@pytest.mark.parametrize("context", [[], [{"key": "server", "value": "a"}], None,
                                      {"server": []}, {"server": 42}, {"server": [True]},
                                      {"server": ["a", {}]}, {"server": "global"},
                                      {"world": ["a", "GLOBAL"]}])
def test_invalid_or_java_dropped_context_rejects_entire_mixed_batch(context):
    rejected({"changes": [holder(nodes=[node("valid"), node("bad", context=context)])]}, "contexts")


@pytest.mark.parametrize("value", ["false", 0, 1, None, [], {}])
def test_no_boolean_coercion(value):
    rejected({"changes": [holder(nodes=[node("valid"), node(value=value)])]}, "node_value")


@pytest.mark.parametrize("expiry", [None, 0, -1, True, "2000", 2000.5, 31556889864403200])
def test_invalid_expiry_rejects_batch(expiry):
    rejected({"changes": [holder(nodes=[node("valid"), node(expiry=expiry)])]}, "expiry")


@pytest.mark.parametrize("expiry", [999, 1000])
def test_new_expired_node_rejected(expiry):
    rejected({"changes": [holder(nodes=[node(expiry=expiry)])]}, "expiry")


def test_existing_expired_temp_can_be_removed_not_auto_filtered():
    result = plan({"changes": [holder()]}, [holder(nodes=[node(expiry=1)])])
    assert result.required_permissions == ("luckperms.user.permission.unsettemp",)
    assert result.changes[0].removed[0].expiry == 1


def test_normal_parent_weight_display_strategy():
    old = [node("group.old", type="inheritance"), node("weight.1", type="weight"),
           node("displayname.Old", type="display_name")]
    new = [node("GROUP.NEW", type="inheritance", context={"server": ["a", "b"]}),
           node("WEIGHT.+002", type="weight"), node("DisplayName.New", type="display_name")]
    result = plan({"changes": [holder("group", "staff", new)]}, [holder("group", "staff", old)])
    assert result.required_permissions == ("luckperms.group.parent.add", "luckperms.group.parent.remove",
                                           "luckperms.group.setdisplayname", "luckperms.group.setweight")
    assert {n.key for n in result.changes[0].after} == {"group.new", "weight.2", "displayname.New"}


@pytest.mark.parametrize("key", ["group.staff", "weight.3", "displayname.Hello"])
@pytest.mark.parametrize("kwargs", [{"value": False}, {"expiry": 2000}])
def test_unsupported_special_value_or_temp_reject(key, kwargs):
    value = kwargs.get("value", True)
    rejected({"changes": [holder("group", "staff", [node("valid"), node(key, value, **{k: v for k, v in kwargs.items() if k != "value"})])]},
             "unsupported_special_value", [holder("group", "staff")])


@pytest.mark.parametrize("key", ["weight.2", "displayname.X"])
def test_user_weight_display_reject(key):
    rejected({"changes": [holder(nodes=[node(key)])]}, "unsupported_type")


@pytest.mark.parametrize("key", ["weight.bad", "weight.2147483648", "group.", "displayname.", "r="])
def test_malformed_special_marker_never_treated_as_plain_permission(key):
    rejected({"changes": [holder(nodes=[node(key)])]}, "node_key")


@pytest.mark.parametrize("key,type", [("group.staff", "permission"), ("weight.3", "permission"),
                                       ("meta.a.b", "permission"), ("plain", "inheritance"),
                                       ("R=abc", "permission"), ("plain", "unknown")])
def test_type_spoofing_rejected(key, type):
    rejected({"changes": [holder(nodes=[node(key, type=type)])]}, "node_type")


def test_regex_kept_as_regex_no_python_regex_evaluation():
    result = plan({"changes": [holder(nodes=[node("R=(?<java>.*)", type="regex_permission")])]})
    assert result.changes[0].added[0].key == "r=(?<java>.*)"
    assert result.required_permissions == ("luckperms.user.permission.set",)


@pytest.mark.parametrize("kind,id", [("user", OTHER), ("group", "outside")])
def test_malicious_out_of_scope_change_or_delete(kind, id):
    rejected({"changes": [holder(nodes=[node("valid")]), holder(kind, id)]}, "scope")
    rejected({"changes": [holder(nodes=[node("valid")])], f"{kind}Deletions": [id]}, "scope")


@pytest.mark.parametrize("payload", [
    {"scope": {"users": [OTHER]}}, {"rename": []}, {"unknown": False},
    {"changes": [{"type": "user", "id": USER, "nodes": [], "name": "ignored"}]},
    {"changes": [holder(nodes=[node(metadata={})])]},
    {"changes": [holder(nodes=[node(contexts={})])]},
    {"changes": [holder(nodes=[node(extra=True)])]},
    {"changes": None}, {"userDeletions": USER}, {"sessionId": None}])
def test_unknown_fields_and_structures_never_silently_ignored(payload):
    rejected(payload, "structure")


@pytest.mark.parametrize("payload,code", [
    ({"trackDeletions": ["staff"]}, "unsupported_track"),
    ({"changes": [{"type": "track", "id": "staff", "nodes": []}]}, "unsupported_type"),
    ({"changes": [holder(), holder()]}, "duplicate_holder"),
    ({"changes": [holder()], "userDeletions": [USER]}, "duplicate_holder"),
    ({"userDeletions": [USER, USER]}, "duplicate_holder"),
    ({"changes": [holder(nodes=[node(), node()])]}, "duplicate_node")])
def test_mixed_unsupported_or_duplicate_is_whole_batch_rejection(payload, code):
    rejected(payload, code)


@pytest.mark.parametrize("bad", ["42", USER.upper().replace("42", "AF"), "uuid:" + USER, None, True])
def test_user_ids_must_be_canonical_uuid(bad):
    with pytest.raises(EditorPolicyError):
        EditorScope(allowed_users=[bad])


def test_snapshot_scope_is_exact_and_creation_cannot_cross_scope():
    scope = EditorScope(allowed_users=[USER])
    for holders in ([], [holder(), holder()], [holder(), holder(id=OTHER)]):
        with pytest.raises(EditorPolicyError) as exc:
            EditorSnapshot.from_payload(scope, holders)
        assert exc.value.code == "snapshot_scope"
    initial = EditorSnapshot.from_payload(scope, [holder()])
    other_scope, other = snapshot([holder(id=OTHER)])
    with pytest.raises(EditorPolicyError) as exc:
        plan_editor_response({}, initial, other, scope=scope, now=NOW)
    assert exc.value.code == "snapshot_scope"
    with pytest.raises(EditorPolicyError):
        plan_editor_response({}, initial, initial, scope=other_scope, now=NOW)


@pytest.mark.parametrize("changed", [node(value=False), node(expiry=2000), node(context={"server": ["a", "b"]}), node("other")])
def test_full_current_nodes_conflict_rejects_entire_batch(changed):
    rejected({"changes": [holder(nodes=[node("valid")])]}, "conflict",
             [holder(nodes=[node()])], [holder(nodes=[changed])])


def test_conflict_in_unedited_scope_holder_also_rejects():
    initial = [holder(), holder("group", "staff")]
    rejected({"changes": [holder(nodes=[node()])]}, "conflict", initial,
             [holder(), holder("group", "staff", [node()])])


@pytest.mark.parametrize("operation", ["add", "remove", "false", "expiry", "context", "delete"])
@pytest.mark.parametrize("kind,id", [("user", USER), ("group", "staff")])
def test_reserved_inheritance_any_difference_or_holder_delete_rejected(operation, kind, id):
    protected = node("group." + RESERVED)
    before = [] if operation == "add" else [protected]
    after = [] if operation == "remove" else [protected]
    if operation == "false":
        after = [node("GROUP." + RESERVED.upper(), False)]
    if operation == "expiry":
        after = [node("group." + RESERVED, expiry=2000)]
    if operation == "context":
        after = [node("group." + RESERVED, context={"server": ["a", "b"]})]
    payload = {f"{kind}Deletions": [id]} if operation == "delete" else {"changes": [holder(kind, id, after)]}
    rejected(payload, "protected", [holder(kind, id, before)])


def test_unchanged_managed_inheritance_can_coexist_with_ordinary_edit():
    protected = node("group." + RESERVED)
    result = plan({"changes": [holder(nodes=[protected, node()])]}, [holder(nodes=[protected])])
    assert result.required_permissions == ("luckperms.user.permission.set",)
    assert len(result.changes[0].after) == 2


@pytest.mark.parametrize("payload", [{"changes": [holder("group", RESERVED, [node()])]}, {"groupDeletions": [RESERVED]}])
def test_reserved_group_itself_cannot_change_or_delete(payload):
    rejected(payload, "protected", [holder("group", RESERVED)])


@pytest.mark.parametrize("key", ["meta.a.b", "prefix.10.hello", "suffix.10.hello"])
def test_unchanged_special_meta_preserved_but_diff_and_deletion_rejected(key):
    existing = node(key)
    result = plan({"changes": [holder(nodes=[existing, node()])]}, [holder(nodes=[existing])])
    assert result.required_permissions == ("luckperms.user.permission.set",)
    assert existing["key"] in {n.key for n in result.changes[0].after}
    rejected({"userDeletions": [USER]}, "unsupported_meta", [holder(nodes=[existing])])
    rejected({"changes": [holder(nodes=[existing])]}, "unsupported_meta")
    rejected({"changes": [holder(nodes=[node()])]}, "unsupported_meta", [holder(nodes=[existing])])
    assert plan({"changes": [holder(nodes=[existing])]}, [holder(nodes=[existing])]).changes == ()


def test_deletions_require_exact_command_permissions_and_keep_before():
    result = plan({"userDeletions": [USER], "groupDeletions": ["staff"]},
                  [holder(nodes=[node(value=False)]), holder("group", "staff")])
    assert result.required_permissions == ("luckperms.group.delete", "luckperms.user.delete")
    assert result.deletions[1].before[0].value is False
    assert result.to_payload()["trackDeletions"] == []


def test_stable_immutable_plan_payload_copy_and_no_input_mutation():
    before = [holder(), holder("group", "staff")]
    payload = {"changes": [holder(nodes=[node("z"), node("a")]), holder("group", "staff", [node("p")])]}
    original = deepcopy(payload)
    first = plan(payload, before)
    assert payload == original
    payload["changes"].reverse()
    payload["changes"][1]["nodes"].reverse()
    second = plan(payload, list(reversed(before)))
    assert first == second
    assert original["changes"][0]["nodes"] == [node("z"), node("a")]
    with pytest.raises(FrozenInstanceError):
        first.changes = ()
    output = first.to_payload()
    output["changes"][0]["nodes"].clear()
    assert first.changes[0].after
    assert plan({}).changes == ()


@pytest.mark.parametrize("existing", [node("group.staff", False), node("group.staff", expiry=2000),
                                       node("weight.3", False), node("displayname.Old", expiry=2000)])
def test_unchanged_unsupported_special_preserved_with_ordinary_group_edit(existing):
    result = plan({"changes": [holder("group", "staff", [existing, node()])]},
                  [holder("group", "staff", [existing])])
    assert result.required_permissions == ("luckperms.group.permission.set",)
    assert len(result.changes[0].after) == 2


def test_manual_dataclass_snapshot_cannot_smuggle_unknown_nodes():
    from nonebot_plugin_onebot_luckperms.backend.models import PermissionNode
    scope = EditorScope(allowed_users=[USER])
    with pytest.raises(EditorPolicyError):
        EditorSnapshot(scope, (HolderSnapshot("user", USER, (PermissionNode("group.staff", type="permission"),)),))
