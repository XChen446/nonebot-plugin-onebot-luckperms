"""Real YAML loading in pytest's temporary workspace; no system configuration writes."""
import pytest
import yaml

from nonebot_plugin_onebot_luckperms import message
from nonebot_plugin_onebot_luckperms.backend.models import (
    BackendError, BackendHTTPError, BackendProtocolError,
)
from nonebot_plugin_onebot_luckperms.editor.bridge import BridgeHTTPError

NEW_KEYS = (
    'permission_denied', 'backend_unavailable', 'backend_auth_failed',
    'backend_rejected', 'target_not_found', 'invalid_arguments', 'write_unknown',
    'editor_unconfigured', 'editor_opened', 'editor_manual', 'editor_applied',
    'editor_partial', 'editor_unknown', 'editor_rejected',
)


@pytest.fixture(autouse=True)
def isolate_messages(monkeypatch):
    monkeypatch.setattr(message, '_messages', {})
    monkeypatch.setattr(message, '_loaded_path', None)


@pytest.mark.parametrize('key', NEW_KEYS)
def test_new_defaults_are_chinese_without_config(key):
    result = message.msg(key)
    assert result != key
    assert any('\u4e00' <= c <= '\u9fff' for c in result)


async def test_real_yaml_overrides_every_new_key(tmp_path):
    path = tmp_path / 'workspace' / 'data' / 'oblp' / 'messages.yml'
    path.parent.mkdir(parents=True)
    overrides = {key: f'自定义反馈：{key}' for key in NEW_KEYS}
    path.write_text(yaml.safe_dump(overrides, allow_unicode=True), encoding='utf-8')
    before = path.read_bytes()
    await message.load_messages(str(path))
    assert message._loaded_path == path
    for key, value in overrides.items():
        assert message.msg(key) == value
    assert path.read_bytes() == before


async def test_old_yaml_is_retained_and_inactive_keys_still_load(tmp_path):
    path = tmp_path / 'messages.yml'
    raw = 'group_cloned: "旧配置 {name} => {new_name}"\neditor_failed: "旧反馈 {error}"\n'
    path.write_text(raw, encoding='utf-8')
    await message.load_messages(str(path))
    assert path.read_text(encoding='utf-8') == raw
    assert message.msg('group_cloned', name='a', new_name='b') == '旧配置 a => b'
    assert message.msg('editor_failed', error=RuntimeError('remote-secret')) == '旧反馈 [已隐藏]'
    assert 'inactive compatibility entries' in message.__doc__
    assert message.msg('editor_applied') != 'editor_applied'


async def test_export_new_file_only_and_reset_loaded_path(tmp_path):
    path = tmp_path / 'new-workspace' / 'messages.yml'
    await message.load_messages(str(path))
    loaded = yaml.safe_load(path.read_text(encoding='utf-8'))
    assert set(NEW_KEYS) <= loaded.keys()
    assert 'group_cloned' in loaded
    await message.load_messages(str(path))
    assert message._loaded_path == path
    await message.load_messages()
    assert message._loaded_path is None
    assert message.msg('permission_denied') == loaded['permission_denied']


@pytest.mark.parametrize('raw', ['', '[one, two]', 'permission_denied: [not, text]', 'x: ['])
async def test_invalid_yaml_falls_back_without_rewriting(tmp_path, raw):
    path = tmp_path / 'messages.yml'
    path.write_text(raw, encoding='utf-8')
    await message.load_messages(str(path))
    assert message.msg('permission_denied') == message._DEFAULT_MESSAGES['permission_denied']
    assert path.read_text(encoding='utf-8') == raw


def test_missing_placeholder_preserves_whole_template():
    message._messages['invalid_arguments'] = '用法 {usage}；缺少 {missing}'
    assert message.msg('invalid_arguments', usage='help') == '用法 {usage}；缺少 {missing}'
    assert message.msg('invalid_arguments') == '用法 {usage}；缺少 {missing}'
    assert message.msg('unknown-key') == 'unknown-key'


def test_safe_normal_parameters_and_numeric_format():
    message._messages['user_created'] = '用户 {user_id}；数量 {count:03d}'
    assert message.msg('user_created', user_id='42', count=2) == '用户 42；数量 002'
    assert 'permission set <node>' in message.msg('invalid_arguments', usage='permission set <node>')


@pytest.mark.parametrize('name', [
    'token', 'api_key', 'bridge_key', 'remoteerror', 'error', 'response',
    'exception', 'password', 'authorization', 'application_code',
])
def test_sensitive_parameters_never_echo_even_in_custom_templates(name):
    message._messages['editor_failed'] = '反馈 {' + name + '}'
    assert message.msg('editor_failed', **{name: 'TOPSECRET'}) == '反馈 [已隐藏]'


def test_arbitrary_objects_and_traversal_do_not_expose_secrets():
    class Hostile:
        def __str__(self):
            raise AssertionError('must not stringify remote data')

        def __format__(self, spec):
            raise AssertionError('must not format remote data')

    message._messages['editor_failed'] = '{detail} {detail.secret} {detail[secret]}'
    assert message.msg('editor_failed', detail=Hostile()) == '[已隐藏] [已隐藏] [已隐藏]'


@pytest.mark.parametrize('value', [
    'Bearer TOPSECRET', 'token=TOPSECRET', 'api_key:TOPSECRET',
    'https://user:TOPSECRET@example.invalid/',
    'https://example.invalid/editor?token=TOPSECRET&view=1',
])
def test_secret_text_in_ordinary_parameters_is_redacted(value):
    message._messages['target_not_found'] = '{target}'
    assert 'TOPSECRET' not in message.msg('target_not_found', target=value)


def test_editor_url_and_manual_instruction_without_echoing_apply_code():
    url = 'https://editor.example.invalid/session/public-id'
    assert url in message.msg('editor_opened', url=url)
    # The copy must name the real command a user has to type; rename it and this fails.
    assert '/lp applyedits' in message.msg('editor_opened', url=url)
    assert '/lp applyedits' in message.msg('editor_manual')
    assert 'TOPSECRET' not in message.msg('editor_apply_ok', code='TOPSECRET')


def test_distinct_outcomes_never_share_the_same_warning():
    """Users must be able to tell these apart, whatever the wording becomes."""
    outcomes = ('editor_applied', 'editor_partial', 'editor_unknown', 'editor_rejected', 'write_unknown')
    rendered = {key: message.msg(key) for key in outcomes}
    assert len(set(rendered.values())) == len(outcomes)
    assert all(rendered.values())


@pytest.mark.parametrize('status,write,target,expected', [
    (404, False, 'group-a', 'target_not_found'),
    (404, False, None, 'backend_unavailable'),
    (404, True, 'group-a', 'backend_rejected'),
    (401, False, None, 'backend_auth_failed'),
    (403, False, 'group-a', 'backend_auth_failed'),
    (401, True, None, 'backend_auth_failed'),
    (403, True, 'group-a', 'backend_auth_failed'),
    (400, False, None, 'backend_rejected'),
    (422, True, None, 'backend_rejected'),
    (500, False, 'group-a', 'backend_unavailable'),
    (500, True, 'group-a', 'write_unknown'),
    (503, True, None, 'write_unknown'),
    (408, True, None, 'write_unknown'),
    (429, False, None, 'backend_unavailable'),
])
def test_backend_http_classification(status, write, target, expected):
    error = BackendHTTPError(status)
    before = vars(error).copy()
    key = message.format_backend_error(error, write, target)
    assert key == expected
    assert vars(error) == before
    assert key != 'permission_denied'
    assert message.msg(key) != key


@pytest.mark.parametrize('error', [
    TimeoutError('remote-secret'), OSError('remote-secret'),
    BackendError('remote-secret'), BackendProtocolError('remote-secret'),
    RuntimeError('Bearer remote-secret'),
])
@pytest.mark.parametrize('write', [False, True])
def test_transport_and_protocol_classification_do_not_render_error(error, write):
    key = message.format_backend_error(error, write, target='secret-target')
    assert key == ('write_unknown' if write else 'backend_unavailable')
    result = message.msg(key)
    assert 'remote-secret' not in result
    assert 'secret-target' not in result


def test_bridge_http_and_classifier_are_configuration_independent():
    message._messages['backend_auth_failed'] = '自定义后端鉴权反馈'
    assert message.format_backend_error(BackendHTTPError(403)) == 'backend_auth_failed'
    assert message.msg(message.format_backend_error(BackendHTTPError(403))) == '自定义后端鉴权反馈'
    assert message.format_backend_error(BridgeHTTPError(401, code='unauthorized')) == 'backend_auth_failed'
    assert message.format_backend_error(BridgeHTTPError(403)) == 'editor_rejected'
    # A known reason code gets its own sentence instead of a generic rejection.
    assert message.format_backend_error(BridgeHTTPError(403, code='permission_denied')) == 'editor_apply_permission'
    assert message.format_backend_error(BridgeHTTPError(403, code='proposal_session_mismatch')) == 'editor_code_mismatch'
    assert message.format_backend_error(BridgeHTTPError(403, code='protected_group')) == 'editor_reserved_group'
    assert message.format_backend_error(BridgeHTTPError(403), True) == 'editor_unknown'
    assert message.format_backend_error(BridgeHTTPError(500), True) == 'editor_unknown'


@pytest.mark.parametrize('raw',['deny: [Bearer TOPSECRET','deny: !!python/object:TOPSECRET {}'])
async def test_yaml_error_logging_never_formats_problem_line(tmp_path,monkeypatch,raw):
    records = []
    monkeypatch.setattr(message.logger,'warning',lambda text,*args: records.append(text.format(*args)))
    path = tmp_path / 'TOPSECRET.yml'
    path.write_text(raw,encoding='utf-8')
    await message.load_messages(str(path))
    assert message._loaded_path is None and message.msg('deny') == message._DEFAULT_MESSAGES['deny']
    assert any('category=configuration' in record and 'phase=message_load' in record for record in records)
    assert all('TOPSECRET' not in record and str(path) not in record for record in records)


async def test_read_failure_does_not_stringify_exception(tmp_path,monkeypatch):
    class Trap(OSError):
        def __str__(self): raise AssertionError('secret str')
        def __repr__(self): raise AssertionError('secret repr')
    path = tmp_path / 'exists.yml'
    path.write_text('deny: ok',encoding='utf-8')
    def fail(path): raise Trap()
    records = []
    monkeypatch.setattr(message,'_read_file',fail)
    monkeypatch.setattr(message.logger,'warning',lambda text,*args: records.append(text.format(*args)))
    await message.load_messages(str(path))
    assert message._loaded_path is None and 'category=filesystem' in records[0]


def test_template_literal_secret_redacted_even_with_missing_placeholder():
    message._messages['editor_failed'] = 'Bearer TOPSECRET {missing}'
    assert 'TOPSECRET' not in message.msg('editor_failed',usage='local')
    assert 'TOPSECRET' not in message.msg('editor_failed')
