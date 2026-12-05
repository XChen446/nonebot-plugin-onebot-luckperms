"""CI-only structural JVM observation; no raw logs or exception messages exported.

The test owner's output hook parses and discards every chunk. Production output
is still discarded without capture, and Java property queries are handled by
java-utilities. Only bounded exception names and strict frames survive.
"""
from collections import deque
import re
import time

LINE_LIMIT = 2048
CLASS_LIMIT = 40
FRAME_LIMIT = 80
_IDENTIFIER = r"[A-Za-z_$][A-Za-z0-9_$]{0,63}"
_CLASS = rf"{_IDENTIFIER}(?:\.{_IDENTIFIER})+"
_EXCEPTION = re.compile(rf'^(?:Caused by: |Suppressed: |Exception in thread "main" )?({_CLASS}(?:Exception|Error))(?::.*)?$')
_FRAME = re.compile(rf'^\s+at (?:(?:{_CLASS})(?:@[0-9.]+)?/)?({_CLASS})\.({_IDENTIFIER})\(({_IDENTIFIER}\.java):([1-9][0-9]{{0,5}})\)$')
_ANSI_COLOR = re.compile(r'\x1b\[[0-9;]*m')
_LOG_PREFIX = re.compile(r'^(?:\[[0-9:., -]{5,30}\] (?:ERROR|WARN) |\[[A-Za-z0-9_. -]{1,64}\] (?:ERROR|WARN) (?:me\.lucko\.[A-Za-z0-9_.$]+|io\.javalin\.[A-Za-z0-9_.$]+) - )')
# Syntax is not a universal scrubber. Reject unfamiliar namespaces/opaque names;
# messages, JSON, URLs, paths, hashes, arguments and environment are never emitted.
_PREFIXES = ('java.', 'javax.', 'me.lucko.', 'net.luckperms.', 'org.h2.',
             'org.slf4j.', 'io.javalin.', 'com.zaxxer.', 'org.eclipse.jetty.',
             'org.oblp.editorbridge.', 'me.lucko.luckperms.rest.')
_OPAQUE = re.compile(r'[A-Fa-f0-9]{16,}|[A-Za-z0-9_$]{32,}')
_SENSITIVE = re.compile(r'authorization|bearer|token|password|secret|private.?key|rest.?key|bridge.?key', re.I)


class StreamEvidence:
    def __init__(self, secrets=()):
        self.secrets = tuple(v for v in secrets if isinstance(v, str) and v)
        self.classes = deque(maxlen=CLASS_LIMIT)
        self.frames = deque(maxlen=FRAME_LIMIT)
        self.pending = bytearray()
        self.oversized = False
        self.bytes_received = self.events = self.truncated_lines = self.evicted = 0
        self.failure_class = None
        self.logging_signals = set()

    def __len__(self):
        return 0  # Preserve continuous production drain, not its first-8-KiB cache.

    def extend(self, chunk):
        self.bytes_received += len(chunk)
        if self.failure_class:
            return
        try:
            # Bound pending even when no newline ever arrives; discard the entire
            # oversized line, never parse a suffix as a fresh frame/exception.
            for part in chunk.splitlines(keepends=True):
                ended = part.endswith(b'\n')
                if not self.oversized:
                    if len(self.pending) + len(part) > LINE_LIMIT:
                        self.pending.clear()
                        self.oversized = True
                        self.truncated_lines += 1
                    else:
                        self.pending.extend(part)
                if ended:
                    if not self.oversized:
                        self._line(self.pending.decode('utf-8', errors='replace').rstrip('\r\n'))
                    self.pending.clear()
                    self.oversized = False
        except Exception as error:
            self.failure_class = type(error).__name__ if type(error) in (ValueError, TypeError, UnicodeError, RuntimeError) else 'ObserverError'
            self.pending.clear()

    def _line(self, line):
        line = _ANSI_COLOR.sub('', line)
        if line == 'SLF4J: Failed to load class "org.slf4j.impl.StaticLoggerBinder".':
            self.logging_signals.add('SLF4J_BINDER_MISSING')
        elif line == 'SLF4J: Defaulting to no-operation (NOP) logger implementation':
            self.logging_signals.add('NOP_LOGGER_ACTIVE')
        elif line == 'SLF4J: No SLF4J providers were found.':
            self.logging_signals.add('SLF4J_PROVIDER_MISSING')
        line = _LOG_PREFIX.sub('', line, count=1)
        match = _EXCEPTION.fullmatch(line)
        if match:
            name = match.group(1)  # Never inspect/export the arbitrary message.
            if (name.startswith(_PREFIXES) and not any(_OPAQUE.search(part) for part in name.split('.'))
                    and not _SENSITIVE.search(name)
                    and not any(secret in name for secret in self.secrets)):
                self._append(self.classes, name)
            return
        if _SENSITIVE.search(line) or any(secret in line for secret in self.secrets):
            return
        match = _FRAME.fullmatch(line)
        if match:
            owner, method, file, number = match.groups()
            if owner.startswith(_PREFIXES) and not any(_OPAQUE.search(part) for part in (*owner.split('.'), method, file[:-5])):
                self._append(self.frames, {'class': owner, 'method': method,
                                          'file': file, 'line': int(number)})
            return

    def _append(self, queue, value):
        self.events += 1
        self.evicted += int(len(queue) == queue.maxlen)
        queue.append(value)

    def snapshot(self):
        # Observe a bounded final line without newline; messages remain discarded.
        if self.pending and not self.oversized and not self.failure_class:
            try:
                self._line(self.pending.decode('utf-8', errors='replace').rstrip('\r\n'))
            except Exception:
                self.failure_class = 'ObserverError'
            self.pending.clear()
        return {'recognized_classes': list(self.classes), 'frames': list(self.frames),
                'logging_signals': sorted(self.logging_signals),
                'event_count': self.events, 'bytes_received': self.bytes_received,
                'bytes_dropped': self.bytes_received, 'truncated_lines': self.truncated_lines,
                'events_evicted': self.evicted, 'partial_line_discarded': bool(self.pending),
                'observer_failure_class': self.failure_class}


async def _drain(stream, sink):
    while chunk := await stream.read(4096):
        sink.extend(chunk)


def observed_process_class(base, evidence):
    """Observe only the owned runtime process; property queries stay independent."""
    class ObservedProcess(base):
        async def _adopt(self, argv, cwd, env):
            known_secrets = [value for key, value in (env or {}).items()
                             if _SENSITIVE.search(key) or len(value) >= 16]
            self._evidence_streams = [StreamEvidence(known_secrets) for _ in range(2)]
            evidence['streams'] = self._evidence_streams
            try:
                await super()._adopt(argv, cwd, env)
            finally:
                evidence['pid'] = self.pid

        async def _drain_output(self, stream):
            index = 0 if stream is self._process.stdout else 1
            await _drain(stream, self._evidence_streams[index])
    return ObservedProcess


def safe_error_class(error):
    name = type(error).__name__
    allowed = {'ManagedStandaloneError', 'ManagedProcessError', 'JavaVersionError',
               'ArtifactError', 'ReadRetryExhausted', 'AssertionError', 'ValueError',
               'TypeError', 'RuntimeError', 'TimeoutError', 'CancelledError',
               'OSError', 'PermissionError', 'FileNotFoundError', 'ClientConnectorError'}
    return name if name in allowed else 'UnexpectedError'


def observed_standalone_class(runtime, evidence):
    """Test-owner observation only. No readiness decision or response-body changes."""
    class ObservedStandalone(runtime.ManagedStandalone):
        async def _start(self, spec):
            original = runtime.ManagedJavaProcess
            runtime.ManagedJavaProcess = observed_process_class(original, evidence)
            evidence['phase'] = 'PROVISIONING'
            try:
                return await super()._start(spec)
            except BaseException as error:
                evidence['failure_class'] = safe_error_class(error)
                evidence['failure_stage'] = evidence['phase']
                from nonebot_plugin_onebot_luckperms.faults import Fault
                fault = getattr(error, 'fault', None)
                if isinstance(fault, Fault):
                    evidence['fault'] = {'category': fault.category, 'phase': fault.phase,
                                         'source': fault.source, 'status': fault.status,
                                         'attempts': fault.attempts, 'requests': fault.requests}
                raise
            finally:
                runtime.ManagedJavaProcess = original

        async def _wait_ready(self, version):
            evidence['phase'] = 'STARTUP'
            return await super()._wait_ready(version)

        async def _health(self, session, url, key):
            label = 'rest' if url == self._rest_url else 'bridge'
            class Session:
                def get(self, *args, **kwargs):
                    started = time.monotonic()
                    request = session.get(*args, **kwargs)
                    class Context:
                        async def __aenter__(self):
                            response = await request.__aenter__()
                            observations = evidence.setdefault('health_observations', [])
                            if len(observations) < 200:
                                observations.append({'endpoint': label, 'status': response.status,
                                    'elapsed_ms': round((time.monotonic() - started) * 1000),
                                    'observed_at_ms': round(time.monotonic() * 1000)})
                            return response
                        async def __aexit__(self, *exc):
                            return await request.__aexit__(*exc)
                    return Context()
            return await super()._health(Session(), url, key)

        async def _cleanup(self, timeout=None):
            try:
                return await super()._cleanup(timeout=timeout)
            except BaseException as error:
                failures = evidence.setdefault('cleanup_errors', [])
                if len(failures) < 10:
                    failures.append(safe_error_class(error))
                raise
    return ObservedStandalone


def snapshot(evidence):
    streams = evidence.get('streams', [])
    out = {'source': 'JVM stream observation', 'pid': evidence.get('pid'),
           'stdout': streams[0].snapshot() if streams else None,
           'stderr': streams[1].snapshot() if streams else None,
           'health_observations': evidence.get('health_observations', []),
           'failure_class': evidence.get('failure_class'),
           'failure_stage': evidence.get('failure_stage'),
           'cleanup_errors': evidence.get('cleanup_errors', []),
           'fault': evidence.get('fault'),
           'policy': 'structural allowlist only; all raw bytes/messages discarded'}
    out['coverage'] = ('NO_PROCESS_OBSERVED' if not streams else
                       'DIAGNOSTIC_EVENTS_CAPTURED' if any(
                           out[k]['event_count'] for k in ('stdout', 'stderr')) else 'NO_MATCHING_TRACE')
    return out
