"""Command mocks verify wire delegation, not official evaluation semantics."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from nonebot_plugin_onebot_luckperms.commands import admin
from nonebot_plugin_onebot_luckperms.backend.models import (
    BackendError, ContextSet, PermissionNode, PermissionDecision, DEFAULT_QUERY_FLAGS,
)
from nonebot_plugin_onebot_luckperms.adapter.identity import subject_for_user, subject_username


class Matcher:
    def __init__(self):
        self.messages = []
        # Mirrors production: the adapter attaches a tracker, so tests can assert
        # on the structured outcome instead of matching human-readable chat copy.
        self.tracker = admin.OperationTracker()

    async def send(self, message):
        self.messages.append(message)


@pytest.fixture
def harness(monkeypatch):
    methods = ('get_nodes add_nodes remove_nodes replace_nodes clear_nodes check '
               'get_user create_user delete_user list_users get_group create_group '
               'delete_group list_groups get_track create_track update_track delete_track '
               'list_tracks promote demote search_users push_update health').split()
    client = SimpleNamespace(**{name: AsyncMock() for name in methods})
    client.create_user.return_value = {'outcomes': ['CLEAN_INSERT']}
    client.create_group.return_value = {'name': 'admin', 'nodes': [], 'metadata': {'meta': {}}}
    client.create_track.return_value = {'name': 'staff', 'groups': []}
    client.get_nodes.return_value = []
    client.get_track.return_value = {'name': 'staff', 'groups': ['default', 'admin']}
    client.check.return_value = PermissionDecision('undefined')
    client.health.return_value = {'healthy': True, 'details': {}}
    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(admin.permission_adapter, 'check_permission', gate)
    monkeypatch.setattr(admin, 'get_backend', lambda: client)
    return client, gate, Matcher(), SimpleNamespace(config=SimpleNamespace(superusers={'42'})), object()


async def dispatch(harness, text):
    client, gate, matcher, bot, event = harness
    import shlex
    await admin._dispatch(bot, event, matcher, shlex.split(text))
    return client, gate, matcher


def tracker(matcher):
    """Structured command outcome; replaces matching on chat copy."""
    return matcher.tracker


def node(key='example.test', *, ctx=(), expiry=None, value=True, type='permission'):
    return PermissionNode(key=key, value=value, expiry=expiry,
                          contexts=ContextSet.from_pairs([{'key': k, 'value': v} for k, v in ctx]), type=type)


@pytest.mark.parametrize('allowed', [False, None])
async def test_denied_superuser_no_fallback_or_write(harness, allowed):
    client, gate, matcher, bot, event = harness
    gate.return_value = allowed
    await dispatch(harness, 'user 42 permission set p true')
    gate.assert_awaited_once_with(bot, event, 'luckperms.user.permission.set')
    client.get_nodes.assert_not_awaited()
    client.add_nodes.assert_not_awaited()
    assert tracker(matcher).result.outcome == 'rejected'


async def test_permission_adapter_exception_fails_closed(harness):
    client, gate, *_ = harness
    gate.side_effect = RuntimeError('secret')
    await dispatch(harness, 'group admin delete')
    client.delete_group.assert_not_awaited()


@pytest.mark.parametrize('kind', ['user', 'group'])
@pytest.mark.parametrize('action,temporary', [('unset', False), ('unsettemp', True)])
async def test_exact_delete_preserves_multivalue_context_and_lifetime(harness, kind, action, temporary):
    client, _, *_ = harness
    chosen = node(ctx=(('server', 'a'), ('server', 'b')), expiry=100 if temporary else None, value=False)
    others = [node(ctx=(('server', 'a'),)), node(ctx=(('server', 'a'), ('server', 'b')), expiry=None if temporary else 200), node()]
    client.get_nodes.return_value = [chosen, *others]
    await dispatch(harness, f'{kind} 42 permission {action} example.test server=b server=a')
    target = subject_for_user('42') if kind == 'user' else '42'
    client.remove_nodes.assert_awaited_once_with(kind, target, [chosen])
    assert client.remove_nodes.await_args.args[2][0] is chosen
    assert len(chosen.to_payload()['context']) == 2
    assert 'type' not in chosen.to_payload()
    client.replace_nodes.assert_not_awaited()
    client.clear_nodes.assert_not_awaited()


async def test_empty_context_only_matches_global_nodes(harness):
    client, *_ = harness
    global_node = node()
    client.get_nodes.return_value = [global_node, node(ctx=(('group_id', 'a'),)), node(expiry=100)]
    await dispatch(harness, 'user 42 permission unset example.test')
    assert client.remove_nodes.await_args.args[2] == [global_node]


@pytest.mark.parametrize('command', ['user 42 permission unset absent', 'user 42 permission unsettemp absent', 'group admin parent clear group_id=a'])
async def test_empty_match_no_write(harness, command):
    client, _, matcher = await dispatch(harness, command)
    client.remove_nodes.assert_not_awaited()
    client.clear_nodes.assert_not_awaited()
    client.add_nodes.assert_not_awaited()
    assert matcher.messages[-1]


async def test_settemp_preserves_permanent_and_other_context(harness, monkeypatch):
    monkeypatch.setattr(admin.time, 'time', lambda: 1000)
    client, *_ = harness
    previous = node(ctx=(('group_id', 'a'),), expiry=100)
    client.get_nodes.return_value = [previous, node(ctx=(('group_id', 'a'),)), node(expiry=200)]
    await dispatch(harness, 'user 42 permission settemp example.test false 5m group_id=a')
    assert client.remove_nodes.await_args.args[2] == [previous]
    args = client.add_nodes.await_args
    assert args.kwargs == {'merge_strategy': 'none'}
    created = args.args[2][0]
    assert created.expiry == 1300 and created.value is False
    assert created.contexts.to_dict() == {'group_id': 'a'}


@pytest.mark.parametrize('tail', ['set p maybe', 'settemp p maybe 1s', 'settemp p true 0', 'settemp p true -1s', 'settemp p true 1.5h', 'unsettemp p 30s', 'unset p invalid', 'set p true empty='])
async def test_invalid_node_parameters_never_write(harness, tail):
    client, *_ = harness
    with pytest.raises(admin.CommandUsageError):
        await dispatch(harness, 'user 42 permission ' + tail)
    client.get_nodes.assert_not_awaited()
    client.add_nodes.assert_not_awaited()
    client.remove_nodes.assert_not_awaited()


async def test_non_atomic_add_failure_reports_partial_state(harness):
    client, *_ = harness
    client.get_nodes.return_value = [node()]
    client.add_nodes.side_effect = BackendError('secret')
    _, _, matcher = await dispatch(harness, 'group admin permission set example.test false')
    client.remove_nodes.assert_awaited_once()
    client.add_nodes.assert_awaited_once()
    # The remove step completed before the add failed: a partial, unrolled write.
    assert tracker(matcher).result.outcome == 'unknown'
    assert 'remove' in tracker(matcher).result.completed_steps
    assert 'secret' not in matcher.messages[-1]


async def test_delete_failure_prevents_add(harness):
    client, *_ = harness
    client.get_nodes.return_value = [node()]
    client.remove_nodes.side_effect = BackendError('secret')
    _, _, matcher = await dispatch(harness, 'group admin permission set example.test false')
    client.add_nodes.assert_not_awaited()
    assert matcher.messages[-1]


async def test_parent_set_exact_permanent_only_and_validate_target(harness):
    client, *_ = harness
    old = node('group.old', ctx=(('group_id', 'a'),), type='inheritance')
    client.get_nodes.return_value = [old, node('group.temp', ctx=(('group_id', 'a'),), expiry=100, type='inheritance'), node('group.global', type='inheritance'), node(ctx=(('group_id', 'a'),))]
    await dispatch(harness, 'user 42 parent set admin group_id=a')
    client.get_group.assert_awaited_once_with('admin')
    assert client.remove_nodes.await_args.args[2] == [old]
    assert client.add_nodes.await_args.args[2][0].key == 'group.admin'


async def test_parent_missing_target_no_delete(harness):
    client, *_ = harness
    client.get_nodes.return_value = [node('group.old', type='inheritance')]
    client.get_group.side_effect = BackendError('404')
    with pytest.raises(BackendError):
        await dispatch(harness, 'user 42 parent set missing')
    client.remove_nodes.assert_not_awaited()


@pytest.mark.parametrize('command,key', [('setweight -5', 'weight.-5'), ('setdisplayname "Admin Team"', 'displayname.Admin Team')])
async def test_group_metadata_nodes_not_entity_fields(harness, command, key):
    client, *_ = harness
    await dispatch(harness, 'group admin ' + command)
    assert client.add_nodes.await_args.args[2][0].key == key
    client.replace_nodes.assert_not_awaited()


@pytest.mark.parametrize('result', ['true', 'false', 'undefined'])
async def test_check_delegates_official_options_and_result(harness, result):
    client, *_ = harness
    client.check.return_value = PermissionDecision(result)
    _, _, matcher = await dispatch(harness, 'check 42 p group_id=a group_id=b')
    args = client.check.await_args
    assert args.args[:2] == (subject_for_user('42'), 'p')
    assert set(args.args[2].flags) == set(DEFAULT_QUERY_FLAGS)
    assert len(args.args[2].contexts.to_pairs()) == 2
    assert args.kwargs == {'kind': 'user'}
    assert result in matcher.messages[0]


@pytest.mark.parametrize('action', ['promote', 'demote'])
async def test_track_promotion_is_official_not_local_membership(harness, action):
    client, *_ = harness
    getattr(client, action).return_value = {'success': False, 'status': 'ambiguous_call'}
    _, _, matcher = await dispatch(harness, f'user 42 {action} staff server=a')
    args = getattr(client, action).await_args.args
    assert args[:2] == (subject_for_user('42'), 'staff')
    assert args[2].to_dict() == {'server': 'a'}
    assert 'ambiguous_call' in matcher.messages[-1]
    client.add_nodes.assert_not_awaited()


async def test_create_uses_canonical_identity_and_platform_username(harness):
    client, *_ = harness
    await dispatch(harness, 'createuser platform:onebot_v11_private:42')
    target = subject_for_user('42')
    # The platform account is provable; the QQ number labels the user, and the
    # opaque subject_username stays only for UUID-only selectors.
    client.create_user.assert_awaited_once_with(target, '42')
    explicit = '11111111-2222-3333-4444-555555555555'
    assert admin._subject('uuid:' + explicit) == str(UUID(explicit))
    assert admin._subject(explicit) != explicit
    await dispatch(harness, 'createuser ' + 'uuid:' + explicit)
    # A bare subject carries no platform account, so the opaque placeholder stays.
    client.create_user.assert_awaited_with(explicit, subject_username(explicit))


@pytest.mark.parametrize('text', ['group admin rename new', 'user 42 clone 43', 'user 42 parent switchprimarygroup admin', 'track staff editor', 'bootstrap'])
async def test_unsupported_is_truthful_without_backend_or_auth(harness, text):
    client, gate, matcher = await dispatch(harness, text)
    assert matcher.messages[-1]
    gate.assert_not_awaited()
    assert not any(method.await_count for method in vars(client).values())


async def test_track_crud_updates_groups_and_specific_authorization(harness):
    client, gate, *_ = harness
    await dispatch(harness, 'track staff append owner')
    assert gate.await_args.args[2] == 'luckperms.track.append'
    client.update_track.assert_awaited_once_with('staff', ['default', 'admin', 'owner'])


async def test_track_remove_empty_is_noop(harness):
    client, *_ = harness
    await dispatch(harness, 'track staff remove missing')
    client.update_track.assert_not_awaited()


async def test_sync_only_messaging(harness):
    client, _, matcher = await dispatch(harness, 'sync 42')
    client.push_update.assert_awaited_once_with(subject_for_user('42'))
    # Sync is a messaging push only; this command must never write local data.
    assert matcher.messages[-1]
    client.add_nodes.assert_not_awaited()
    client.remove_nodes.assert_not_awaited()


async def test_handler_does_not_echo_backend_errors(harness):
    client, _, matcher, bot, event = harness
    client.get_user.side_effect = BackendError('credential remote body')
    arg = SimpleNamespace(extract_plain_text=lambda: 'user 42 info')
    await admin._handler(bot, event, matcher, arg)
    assert 'credential' not in '\n'.join(matcher.messages)
    assert 'remote body' not in '\n'.join(matcher.messages)


async def test_help_documents_every_supported_action(harness):
    """Help is the deliverable, so assert capability coverage rather than wording."""
    _, _, matcher = await dispatch(harness, 'help')
    text = matcher.messages[-1]
    for capability in ('whoami', 'check', 'permission', 'parent', 'promote', 'demote',
                       'setweight', 'setdisplayname', 'listmembers', 'tree', 'sync',
                       'editor', 'applyedits', 'trusteditor', 'unset', 'unsettemp'):
        assert capability in text, capability


@pytest.mark.parametrize('key', ['group.admin', 'GROUP.admin', 'weight.999', 'Weight.1', 'displayname.Admin', 'meta.x.y', 'prefix.1.admin', 'suffix.1.admin'])
@pytest.mark.parametrize('action', ['set', 'unset', 'settemp', 'unsettemp'])
async def test_permission_cannot_cross_node_category(harness, key, action):
    client, *_ = harness
    tail = ' true 1h' if action == 'settemp' else ''
    with pytest.raises(admin.CommandUsageError):
        await dispatch(harness, f'user 42 permission {action} {key}{tail}')
    client.get_nodes.assert_not_awaited()
    client.add_nodes.assert_not_awaited()
    client.remove_nodes.assert_not_awaited()


async def test_permission_allows_official_regex_marker(harness):
    client, *_ = harness
    await dispatch(harness, 'group admin permission set r=example.* true')
    assert client.add_nodes.await_args.args[2][0].key == 'r=example.*'


async def test_weight_rejects_java_integer_overflow_before_delete(harness):
    client, *_ = harness
    with pytest.raises(admin.CommandUsageError):
        await dispatch(harness, 'group admin setweight 2147483648')
    client.get_nodes.assert_not_awaited()
    client.add_nodes.assert_not_awaited()


def test_command_names_match_what_the_backend_accepts():
    assert admin._name('a' * 36) == 'a' * 36
    # Official group names may contain underscores; the reserved group itself does,
    # so a chat-layer rule narrower than the backend blocks real holders.
    assert admin._name('cnkipfel_manage') == 'cnkipfel_manage'
    for invalid in ('a' * 37, '', 'has space', 'a/b', 'a\\b', '.', '..'):
        with pytest.raises(admin.CommandUsageError):
            admin._name(invalid)


def test_commands_have_no_old_semantics():
    import inspect
    source = inspect.getsource(admin)
    for forbidden in ('PermissionEngine', 'PermissionCache', 'get_store', 'webeditor', 'get_effective_nodes', 'SUPERUSER('):
        assert forbidden not in source


def test_username_is_cleaned_and_capped_at_the_official_limit():
    # A nickname is free text the managed person chose, so control characters are
    # dropped and the 16-character official limit is enforced, not negotiated.
    assert admin._username('  Alice  ') == 'Alice'
    assert admin._username('a' * 40) == 'a' * 16
    assert admin._username('bad\x00name\x07') == 'badname'
    for invalid in ('', '   ', '\x01\x02', None, 7):
        with pytest.raises(admin.CommandUsageError):
            admin._username(invalid)


async def test_identity_set_rewrites_stale_meta_and_confirms_by_readback(harness):
    client, gate, matcher, bot, event = harness
    stale = [node('meta.platform.onebot_v11', type='meta'), node('meta.userid.111', type='meta')]
    client.get_nodes.side_effect = [stale, list(admin.identity_nodes('654321'))]
    await dispatch(harness, 'user 654321 identity set')
    # The old pair is removed first: read_identity rejects conflicting duplicates.
    client.remove_nodes.assert_awaited_once()
    client.add_nodes.assert_awaited_once()
    assert '已写入并读回确认' in ' '.join(matcher.messages)


async def test_identity_set_falls_back_to_the_platform_account(harness):
    client, gate, matcher, bot, event = harness
    client.get_nodes.side_effect = [list(admin.identity_nodes('654321'))] * 2
    # No resolver in this fixture, so the sender cannot be proven: the username
    # falls back to the account rather than to a name we could not verify.
    await dispatch(harness, 'user 654321 identity set')
    client.create_user.assert_awaited_once_with(subject_for_user('654321'), '654321')


async def test_identity_info_reports_when_no_account_is_recorded(harness):
    client, gate, matcher, bot, event = harness
    client.get_nodes.return_value = []
    await dispatch(harness, 'user 654321 identity info')
    assert '没有记录平台账号' in ' '.join(matcher.messages)
    client.add_nodes.assert_not_awaited()


async def test_identity_set_uses_the_nickname_only_for_the_sender_itself(harness):
    from nonebot_plugin_onebot_luckperms.adapter.identity import Identity, set_resolver
    client, gate, matcher, bot, event = harness

    class Self:
        async def resolve(self, bot, event):
            return Identity(user_id='654321', platform='onebot_v11')

    set_resolver(Self())
    me = SimpleNamespace(sender=SimpleNamespace(nickname='  小  明\n '))
    try:
        client.get_nodes.side_effect = [list(admin.identity_nodes('654321'))] * 2
        await admin._dispatch(bot, me, matcher, ['user', '654321', 'identity', 'set'])
        # Control characters and stray whitespace never reach the official name.
        client.create_user.assert_awaited_once_with(subject_for_user('654321'), '小  明')
    finally:
        set_resolver(None)

async def test_identity_set_accepts_an_explicit_username_for_others(harness):
    client, gate, matcher, bot, event = harness
    client.get_nodes.side_effect = [list(admin.identity_nodes('654321'))] * 2
    # An operator may label somebody else on purpose; the argument is used as-is
    # after cleaning, so no nickname lookup can override it.
    await dispatch(harness, 'user 654321 identity set "  值班 管理员  "')
    client.create_user.assert_awaited_once()
    assert client.create_user.await_args.args[1] == '值班 管理员'

async def test_meta_set_writes_the_key_into_the_node_and_replaces_same_key(harness):
    client, gate, matcher, bot, event = harness
    stale = node('meta.title.Old', type='meta')
    client.get_nodes.return_value = [stale]
    await dispatch(harness, 'user 654321 meta set title New')
    # Same key must not coexist: the old value is removed before the new node.
    client.remove_nodes.assert_awaited_once_with('user', subject_for_user('654321'), [stale])
    written = client.add_nodes.await_args.args[2][0]
    assert written.key == 'meta.title.New' and written.type == 'meta'


async def test_meta_set_requests_its_own_sub_permission(harness):
    client, gate, matcher, bot, event = harness
    client.get_nodes.return_value = []
    await dispatch(harness, 'user 654321 meta set title New')
    gate.assert_awaited_with(bot, event, 'luckperms.user.meta.set')


async def test_meta_unset_removes_only_that_key(harness):
    client, gate, matcher, bot, event = harness
    keep = node('meta.other.value', type='meta')
    drop = node('meta.title.Old', type='meta')
    client.get_nodes.return_value = [keep, drop]
    await dispatch(harness, 'user 654321 meta unset title')
    client.remove_nodes.assert_awaited_once_with('user', subject_for_user('654321'), [drop])


async def test_meta_settemp_carries_an_expiry(harness):
    client, gate, matcher, bot, event = harness
    client.get_nodes.return_value = []
    await dispatch(harness, 'user 654321 meta settemp title New 1h')
    written = client.add_nodes.await_args.args[2][0]
    assert written.key == 'meta.title.New' and written.expiry is not None


async def test_meta_prefix_is_an_independent_node_type_with_priority_in_the_key(harness):
    client, gate, matcher, bot, event = harness
    same_priority = node('prefix.5.Old', type='prefix')
    client.get_nodes.return_value = [same_priority]
    await dispatch(harness, 'user 654321 meta setprefix 5 New')
    written = client.add_nodes.await_args.args[2][0]
    assert written.key == 'prefix.5.New' and written.type == 'prefix'
    client.remove_nodes.assert_awaited_once_with('user', subject_for_user('654321'), [same_priority])


async def test_meta_addprefix_puts_the_new_text_last(harness):
    client, gate, matcher, bot, event = harness
    client.get_nodes.return_value = [node('prefix.7.Existing', type='prefix')]
    await dispatch(harness, 'user 654321 meta addprefix Added')
    written = client.add_nodes.await_args.args[2][0]
    # "add" appends, so the priority must sit above what is already stored.
    assert written.key == 'prefix.8.Added'


async def test_meta_removeprefix_and_clear_touch_only_their_own_nodes(harness):
    client, gate, matcher, bot, event = harness
    prefix = node('prefix.5.Old', type='prefix')
    kept = node('meta.title.keep', type='meta')
    client.get_nodes.return_value = [prefix, kept]
    await dispatch(harness, 'user 654321 meta removeprefix 5')
    client.remove_nodes.assert_awaited_once_with('user', subject_for_user('654321'), [prefix])


async def test_meta_rejects_a_key_that_would_break_the_node_split(harness):
    client, gate, matcher, bot, event = harness
    with pytest.raises(admin.CommandUsageError):
        await dispatch(harness, 'user 654321 meta set "a.b" value')
    client.add_nodes.assert_not_awaited()

async def test_group_meta_uses_the_group_permission_family(harness):
    client, gate, matcher, bot, event = harness
    client.get_nodes.return_value = []
    await dispatch(harness, 'group staff meta set title New')
    gate.assert_awaited_with(bot, event, 'luckperms.group.meta.set')
    written = client.add_nodes.await_args.args[2][0]
    assert written.key == 'meta.title.New' and written.type == 'meta'


async def test_temp_prefix_carries_priority_text_and_expiry(harness):
    client, gate, matcher, bot, event = harness
    client.get_nodes.return_value = []
    await dispatch(harness, 'user 654321 meta settempprefix 9 VIP 1d')
    written = client.add_nodes.await_args.args[2][0]
    assert written.key == 'prefix.9.VIP' and written.type == 'prefix'
    assert written.expiry is not None


async def test_lazy_registration_writes_identity_only_once_per_subject(harness):
    from nonebot_plugin_onebot_luckperms.adapter.identity import Identity, set_resolver
    client, gate, matcher, bot, event = harness
    admin._registered_subjects.clear()

    class Resolver:
        async def resolve(self, bot, event):
            return Identity(user_id='654321', platform='onebot_v11')

    set_resolver(Resolver())
    me = SimpleNamespace(sender=SimpleNamespace(nickname='小明'))
    try:
        client.get_nodes.return_value = []
        await admin._handler(bot, me, matcher, _Arg('listusers'))
        # First use registers the account and the nickname behind it.
        client.add_nodes.assert_awaited_once()
        assert client.create_user.await_args.args[1] == '小明'
        # The process remembers it, so a second command writes nothing.
        client.add_nodes.reset_mock()
        client.create_user.reset_mock()
        await admin._handler(bot, me, matcher, _Arg('listusers'))
        client.add_nodes.assert_not_awaited()
        client.create_user.assert_not_awaited()
    finally:
        set_resolver(None)
        admin._registered_subjects.clear()


async def test_lazy_registration_does_not_cache_a_failed_attempt(harness):
    from nonebot_plugin_onebot_luckperms.adapter.identity import Identity, set_resolver
    client, gate, matcher, bot, event = harness
    admin._registered_subjects.clear()

    class Resolver:
        async def resolve(self, bot, event):
            return Identity(user_id='654321', platform='onebot_v11')

    set_resolver(Resolver())
    try:
        client.create_user.side_effect = BackendError('storage down')
        await admin._handler(bot, SimpleNamespace(sender=None), matcher, _Arg('listusers'))
        # A failed attempt must not claim the subject, otherwise it never retries.
        assert subject_for_user('654321') not in admin._registered_subjects
        client.create_user.side_effect = None
        client.create_user.return_value = {'outcomes': ['CLEAN_INSERT']}
        await admin._handler(bot, SimpleNamespace(sender=None), matcher, _Arg('listusers'))
        assert subject_for_user('654321') in admin._registered_subjects
    finally:
        set_resolver(None)
        admin._registered_subjects.clear()

async def test_lazy_registration_never_fails_the_command(harness):
    from nonebot_plugin_onebot_luckperms.adapter.identity import Identity, set_resolver
    client, gate, matcher, bot, event = harness
    admin._registered_subjects.clear()

    class Resolver:
        async def resolve(self, bot, event):
            return Identity(user_id='654321', platform='onebot_v11')

    set_resolver(Resolver())
    try:
        client.get_nodes.side_effect = BackendError('storage down')
        await admin._handler(bot, SimpleNamespace(sender=None), matcher, _Arg('listusers'))
        assert matcher.messages  # the command itself still answered
    finally:
        set_resolver(None)
        admin._registered_subjects.clear()

class _Arg:
    """Minimal CommandArg stand-in: _handler only reads plain text from it."""

    def __init__(self, text):
        self._text = text

    def extract_plain_text(self):
        return self._text

async def test_lazy_registration_treats_a_missing_user_as_new_not_as_failure(harness):
    from nonebot_plugin_onebot_luckperms.adapter.identity import Identity, set_resolver
    from nonebot_plugin_onebot_luckperms.backend.models import BackendHTTPError
    client, gate, matcher, bot, event = harness
    admin._registered_subjects.clear()

    class Resolver:
        async def resolve(self, bot, event):
            return Identity(user_id='654321', platform='onebot_v11')

    set_resolver(Resolver())
    try:
        client.get_nodes.side_effect = BackendHTTPError(404)
        await admin._handler(bot, SimpleNamespace(sender=None), matcher, _Arg('listusers'))
        # 404 means "never stored", which is the case registration exists for.
        client.create_user.assert_awaited_once_with(subject_for_user('654321'), '654321')
        client.add_nodes.assert_awaited_once()
        assert subject_for_user('654321') in admin._registered_subjects
    finally:
        set_resolver(None)
        admin._registered_subjects.clear()
