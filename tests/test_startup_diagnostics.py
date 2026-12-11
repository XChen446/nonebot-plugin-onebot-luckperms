"""Offline safe structural evidence only: no JVM, network or raw log files."""
import asyncio
import importlib.util
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_onebot_luckperms.standalone import process

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('startup_diagnostics', ROOT / 'scripts/startup-diagnostics.py')
diag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diag)


@pytest.mark.parametrize('width', [1, 7, 4096])
def test_diagnostic_drain_keeps_late_exception_and_strict_frames(width):
    async def run():
        stream = asyncio.StreamReader()
        sink = diag.StreamEvidence()
        raw = b'ordinary discarded output\n' * 500 + (
            b'java.lang.NullPointerException: default opaqueRootSecret\n'
            b'\tat org.oblp.editorbridge.BridgeServer.health(BridgeServer.java:123)\n')
        task = asyncio.create_task(diag._drain(stream, sink))
        for offset in range(0, len(raw), width):
            stream.feed_data(raw[offset:offset + width])
            await asyncio.sleep(0)
        stream.feed_eof()
        await task
        result = sink.snapshot()
        assert result['recognized_classes'] == ['java.lang.NullPointerException']
        assert result['frames'] == [{'class': 'org.oblp.editorbridge.BridgeServer',
                                     'method': 'health', 'file': 'BridgeServer.java', 'line': 123}]
        assert result['bytes_received'] == result['bytes_dropped'] == len(raw) > 8192
        assert 'opaqueRootSecret' not in json.dumps(result)
        assert len(sink) == 0 and not sink.pending
    asyncio.run(run())


@pytest.mark.parametrize('line', [
    '{"error":"java.lang.NullPointerException", "nodes":["private"]}',
    '\tat java.lang.SecretToken.call(File.java:123)',
    '\tat java.lang.Foo.call(/home/private/File.java:123)',
    '\tat java.lang.Foo.call(C:\\private\\File.java:123)',
    '\tat java.lang.Foo.call(File.java:123) https://private.example',
    '\tat java.lang.Foo.call(File.java:123, private)',
    '\tat unknown.private.Class.call(File.java:123)',
    '\tat java.lang.abcdef0123456789.call(File.java:123)',
    '\tat java.lang.Foo.call(File.java:0)',
    'java.lang.my-known-rest-valueException',
])
def test_sensitive_malformed_unknown_lines_not_selected(line):
    sink = diag.StreamEvidence(['my-known-rest-value'])
    sink.extend((line + '\n').encode())
    result = sink.snapshot()
    assert result['recognized_classes'] == result['frames'] == []
    assert result['event_count'] == 0


@pytest.mark.parametrize('message', [
    'Authorization: Bearer private', 'rest_key=private', 'my-known-rest-value',
    'opaqueValueWithoutSecretLabel', 'http://private.example:123/key',
    '192.168.1.2 me@example.test C:\\Users\\private /home/private',
    '{"nodes":[{"permission":"private.node"}]}',
    '-----BEGIN RSA PRIVATE KEY-----', '\xff\x00badunicode',
])
def test_exception_message_never_exported(message):
    sink = diag.StreamEvidence()
    sink.extend(('Caused by: java.lang.NullPointerException: ' + message + '\n').encode())
    result = sink.snapshot()
    assert result['frames'] == []
    assert message not in json.dumps(result)
    assert result['recognized_classes'] in ([], ['java.lang.NullPointerException'])


def test_oversized_line_entirely_discarded_and_no_suffix_forgery():
    sink = diag.StreamEvidence()
    sink.extend(b'x' * (diag.LINE_LIMIT + 1))
    assert len(sink.pending) <= diag.LINE_LIMIT
    sink.extend(b'\tat java.lang.Foo.call(File.java:123)\n')
    sink.extend(b'java.lang.NullPointerException\n')
    result = sink.snapshot()
    assert result['frames'] == [] and result['truncated_lines'] == 1
    assert result['recognized_classes'] == ['java.lang.NullPointerException']


def test_event_tail_bounded_and_counts_explicit():
    sink = diag.StreamEvidence()
    for i in range(1000):
        sink.extend(f'java.lang.NullPointerException\n\tat java.lang.Foo.call(File.java:{i + 1})\n'.encode())
    result = sink.snapshot()
    assert len(result['recognized_classes']) == diag.CLASS_LIMIT
    assert len(result['frames']) == diag.FRAME_LIMIT
    assert result['frames'][-1]['line'] == 1000
    assert result['event_count'] == 2000 and result['events_evicted'] == 1880


def test_parser_error_only_class_and_continues_discarding(monkeypatch):
    sink = diag.StreamEvidence()
    def fail(line):
        raise ValueError('private parser payload')
    monkeypatch.setattr(sink, '_line', fail)
    sink.extend(b'first\n')
    sink.extend(b'later discarded\n')
    result = sink.snapshot()
    assert result['observer_failure_class'] == 'ValueError'
    assert result['bytes_received'] == len(b'first\nlater discarded\n')
    assert 'private' not in json.dumps(result)


class FakeProcess:
    def __init__(self, exited=False):
        self.pid = 123456
        self.returncode = 1 if exited else None
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.stdout.feed_eof()
        self.stderr.feed_data(b'java.lang.NullPointerException: opaque\n')
        self.stderr.feed_eof()
        self.exited = asyncio.Event()
        if exited:
            self.exited.set()

    async def wait(self):
        await self.exited.wait()
        return self.returncode

    def finish(self):
        self.returncode = 0
        self.exited.set()


@pytest.mark.parametrize('exited', [False, True])
async def test_subclass_adopts_original_owner_and_preserves_exit_check(monkeypatch, exited):
    child = FakeProcess(exited)
    monkeypatch.setattr(process.asyncio, 'create_subprocess_exec', AsyncMock(return_value=child))
    evidence = {}
    owner = diag.observed_process_class(process.ManagedJavaProcess, evidence)()
    monkeypatch.setattr(owner, '_signal', lambda kill: child.finish())
    try:
        if exited:
            with pytest.raises(process.ManagedProcessError, match='exited during startup'):
                await owner._start_argv(('java', '-jar', 'fake'), None, {}, 1)
        else:
            await owner._start_argv(('java', '-jar', 'fake'), None, {}, 1)
            assert owner.alive
    finally:
        await owner.close(1)
    assert all(task.done() for task in owner._drainers)
    assert diag.snapshot(evidence)['pid'] == child.pid
    assert diag.snapshot(evidence)['source'] == 'JVM stream observation'


async def test_property_query_does_not_create_runtime_observer(monkeypatch):
    calls, evidence = [], {}
    def lookup(name, **kwargs):
        calls.append((name, kwargs))
        return '21'
    monkeypatch.setattr(process.java_utilities, 'lookup_property', lookup)
    monkeypatch.setattr(process.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=AssertionError('Runtime owner must not perform property query')))
    monkeypatch.setattr(process, 'ManagedJavaProcess', diag.observed_process_class(process.ManagedJavaProcess, evidence))
    assert await process.check_java_version('configured-java') == 21
    assert calls == [('java.specification.version', {'java_executable': 'configured-java', 'use_env': False})]
    assert evidence == {}


async def test_late_spawn_retains_sink_after_constructor_seam_restored(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    child = FakeProcess()
    async def spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        return child
    monkeypatch.setattr(process.asyncio, 'create_subprocess_exec', spawn)
    evidence = {}
    owner = diag.observed_process_class(process.ManagedJavaProcess, evidence)()
    monkeypatch.setattr(owner, '_signal', lambda kill: child.finish())
    task = asyncio.create_task(owner._start_argv(('java', '-jar', 'fake'), None, {}, 1))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.wait_for(owner.wait_closed(), 1)
    assert owner.state == 'closed' and evidence['pid'] == child.pid
    assert all(task.done() for task in owner._drainers)


@pytest.mark.parametrize('prefix', ['[12:34:56] ERROR ',
    '[pool-1-thread-1] ERROR me.lucko.luckperms.extension.rest.RestServer - ',
    '\x1b[31m[12:34:56] ERROR \x1b[0m'])
def test_known_logger_prefixes_keep_structure_only(prefix):
    sink = diag.StreamEvidence()
    sink.extend((prefix + 'java.lang.NullPointerException: private-body\n'
                 '\tat java.base/java.lang.Thread.run(Thread.java:840)\n').encode())
    result = sink.snapshot()
    assert result['recognized_classes'] == ['java.lang.NullPointerException']
    assert result['frames'][0]['class'] == 'java.lang.Thread'
    assert 'private-body' not in json.dumps(result)


def test_bounded_final_line_and_nop_logging_are_explicit():
    sink = diag.StreamEvidence()
    sink.extend(b'SLF4J: Failed to load class "org.slf4j.impl.StaticLoggerBinder".\n'
                b'SLF4J: Defaulting to no-operation (NOP) logger implementation')
    result = sink.snapshot()
    assert result['logging_signals'] == ['NOP_LOGGER_ACTIVE', 'SLF4J_BINDER_MISSING']
    assert not result['recognized_classes'] and not result['frames']
    evidence = {'streams': [sink, diag.StreamEvidence()]}
    assert diag.snapshot(evidence)['coverage'] == 'NO_MATCHING_TRACE'
    assert diag.snapshot({})['coverage'] == 'NO_PROCESS_OBSERVED'
    assert sink.snapshot()['event_count'] == result['event_count']


async def test_observed_cleanup_accepts_production_keyword_and_preserves_error():
    from types import SimpleNamespace
    calls, evidence = [], {}
    class Base:
        async def _cleanup(self, timeout=None):
            calls.append(timeout)
            if timeout == 0:
                raise RuntimeError('private cleanup message')
    owner = diag.observed_standalone_class(SimpleNamespace(ManagedStandalone=Base), evidence)()
    await owner._cleanup(timeout=3)
    with pytest.raises(RuntimeError):
        await owner._cleanup(timeout=0)
    assert calls == [3, 0] and evidence['cleanup_errors'] == ['RuntimeError']
    assert 'private' not in json.dumps(diag.snapshot(evidence))


def test_raw_echo_is_off_by_default(capfd):
    sink = diag.StreamEvidence(['supersecretvalue'])
    sink.extend(b'Exception in thread "main" java.lang.RuntimeException: boom\n')
    captured = capfd.readouterr()
    result = sink.snapshot()
    assert captured.err == '' and captured.out == ''
    assert result['raw_echo_bytes'] == 0
    assert result['bytes_dropped'] == result['bytes_received']
    assert diag.snapshot({'streams': [sink, diag.StreamEvidence()]})['policy'].startswith(
        'structural allowlist only')


def test_raw_echo_redacts_secrets_and_stops_at_the_cap(capfd):
    sink = diag.StreamEvidence(['supersecretvalue'], echo=True, label='stdout')
    sink.extend(b'token=supersecretvalue\n')
    captured = capfd.readouterr().err
    assert 'raw stdout follows' in captured
    assert 'supersecretvalue' not in captured and '***' in captured
    # The echo is published, so it must also be accounted for, not called dropped.
    result = sink.snapshot()
    assert result['raw_echo_bytes'] > 0
    assert result['bytes_dropped'] == result['bytes_received'] - result['raw_echo_bytes']

    capfd.readouterr()
    chunk = b'x' * 65536
    for _ in range(diag.ECHO_LIMIT // len(chunk) + 2):
        sink.extend(chunk)
    tail = capfd.readouterr().err
    assert 'truncated' in tail
    assert sink.snapshot()['raw_echo_bytes'] <= diag.ECHO_LIMIT
    assert diag.snapshot({'streams': [sink, diag.StreamEvidence()], 'raw_echo': True})['policy'].startswith(
        'structural allowlist plus opt-in raw echo')


@pytest.mark.parametrize('env,expected', [
    ({}, False),
    ({'RUNNER_DEBUG': '1'}, True),
    ({'OBLP_CI_DEBUG_TRACEBACK': '1'}, True),
    ({'ACTIONS_STEP_DEBUG': 'TRUE'}, True),
    ({'RUNNER_DEBUG': '0'}, False),
])
def test_raw_echo_switch_only_follows_debug_markers(monkeypatch, env, expected):
    for name in ('RUNNER_DEBUG', 'OBLP_CI_DEBUG_TRACEBACK', 'ACTIONS_STEP_DEBUG'):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert diag._debug_enabled() is expected
