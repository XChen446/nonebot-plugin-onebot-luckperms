"""CI-only structural JVM observation; no raw logs or exception messages exported.

The sink uses the production drainer's capture protocol (len/extend), but never
fills: every chunk is parsed then discarded, including errors after the first
8 KiB. Only bounded Java exception names and strict argument-free frames survive.
"""
from collections import deque
import re

LINE_LIMIT = 2048
CLASS_LIMIT = 40
FRAME_LIMIT = 80
_IDENTIFIER = r"[A-Za-z_$][A-Za-z0-9_$]{0,63}"
_CLASS = rf"{_IDENTIFIER}(?:\.{_IDENTIFIER})+"
_EXCEPTION = re.compile(rf'^(?:Caused by: |Suppressed: |Exception in thread "main" )?({_CLASS}(?:Exception|Error))(?::.*)?$')
_FRAME = re.compile(rf'^\s+at ({_CLASS})\.({_IDENTIFIER})\(({_IDENTIFIER}\.java):([1-9][0-9]{{0,5}})\)$')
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
        match = _EXCEPTION.fullmatch(line)
        if match:
            name = match.group(1)  # Never inspect/export the arbitrary message.
            if (name.startswith(_PREFIXES) and not _OPAQUE.search(name)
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
        return {'recognized_classes': list(self.classes), 'frames': list(self.frames),
                'event_count': self.events, 'bytes_received': self.bytes_received,
                'bytes_dropped': self.bytes_received, 'truncated_lines': self.truncated_lines,
                'events_evicted': self.evicted, 'partial_line_discarded': bool(self.pending),
                'observer_failure_class': self.failure_class}


def observed_process_class(base, evidence):
    """Only runtime's imported constructor is substituted; -version stays original."""
    class ObservedProcess(base):
        async def _adopt(self, argv, cwd, env, capture):
            if capture is not None:
                return await super()._adopt(argv, cwd, env, capture)
            known_secrets = [value for key, value in (env or {}).items()
                             if _SENSITIVE.search(key) or len(value) >= 16]
            streams = [StreamEvidence(known_secrets) for _ in range(2)]
            evidence['streams'] = streams
            try:
                await super()._adopt(argv, cwd, env, streams)
                # Supplying a sink must not bypass the original None-capture exit
                # check. Import locally: helper import remains bootstrap-free.
                if self.returncode is not None:
                    from nonebot_plugin_onebot_luckperms.standalone.process import ManagedProcessError
                    raise ManagedProcessError('Managed process exited during startup')
            finally:
                evidence['pid'] = self.pid
    return ObservedProcess


def snapshot(evidence):
    streams = evidence.get('streams', [])
    return {'source': 'JVM stream observation', 'pid': evidence.get('pid'),
            'stdout': streams[0].snapshot() if streams else None,
            'stderr': streams[1].snapshot() if streams else None,
            'policy': 'structural allowlist only; all raw bytes/messages discarded'}
