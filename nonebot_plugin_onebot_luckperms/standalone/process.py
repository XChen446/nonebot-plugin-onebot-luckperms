"""Own one Standalone JVM; runtime callers decide service readiness.

Supply a verified JAR and working root: Standalone defaults to ``cwd/data``.
No downloads, shell, environment logging, or external-PID ownership are provided.
"""
from __future__ import annotations

import asyncio
import math
import os
from pathlib import Path
import re
import signal
import subprocess
from typing import Mapping


class ManagedProcessError(RuntimeError):
    """Payload-free lifecycle failure."""


class JavaVersionError(ManagedProcessError):
    """Missing, unrecognised, or unsupported Java."""


# Strong references keep ownership alive even if a timed-out caller drops owner.
# Results are observed without logging potentially sensitive exception payloads.
_PENDING: set[asyncio.Task] = set()


def _retain(awaitable) -> asyncio.Task:
    task = asyncio.ensure_future(awaitable)
    _PENDING.add(task)

    def completed(done):
        _PENDING.discard(done)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(completed)
    return task


async def _bounded(awaitable, timeout):
    """Bound callers without wait_for's Python 3.10 completion/cancel race.

    asyncio.wait never cancels its input, and cancellation at its waiter always
    propagates even when the owned task completes in the same loop turn.
    """
    task = _retain(awaitable)
    done, _ = await asyncio.wait((task,), timeout=timeout)
    if not done:
        raise asyncio.TimeoutError
    return task.result()


async def _drain(stream: asyncio.StreamReader, capture: bytearray | None = None):
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            return
        if capture is not None and len(capture) < 8192:
            capture.extend(chunk[:8192 - len(capture)])


def _validate_timeout(value, *, allow_zero=False):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0
            or (value == 0 and not allow_zero)):
        raise ValueError("Timeout must be a finite positive number" if not allow_zero
                         else "Timeout must be a finite nonnegative number")


def _group_options() -> dict:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


class ManagedJavaProcess:
    """Single-use owner. Liveness is not REST readiness.

    Deadlines bound callers, not OS operations: a stuck/late spawn or reaper is
    retained in background tasks. ``stopping`` remains until exit is confirmed.
    POSIX uses our new group; Windows only terminates our process handle. Detached
    descendants are not guaranteed to be stopped. No global process-name kills.
    """

    def __init__(self) -> None:
        self._state = "new"
        self._process: asyncio.subprocess.Process | None = None
        self._spawn_task: asyncio.Task | None = None
        self._close_task: asyncio.Task | None = None
        self._wait_task: asyncio.Task | None = None
        self._drainers: list[asyncio.Task] = []
        self._stop_requested = False

    @property
    def state(self) -> str:
        return self._state

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def returncode(self) -> int | None:
        return self._process.returncode if self._process is not None else None

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def start(
        self, jar_path: str | os.PathLike, data_dir: str | os.PathLike,
        java_command: str | os.PathLike = "java",
        env: Mapping[str, str] | None = None, startup_timeout: float = 10.0,
    ) -> ManagedJavaProcess:
        """Spawn only ``<executable> -jar <verifiedJar>``; return liveness handle.

        Executable paths with spaces are one argument. env is the complete child
        environment (None inherits). startup_timeout is a caller deadline, not a
        readiness check. On failure/cancellation cleanup continues in background;
        call close to confirm completion, or observe state until closed.
        """
        jar, root = Path(jar_path).resolve(strict=True), Path(data_dir).resolve(strict=True)
        if not jar.is_file() or not root.is_dir():
            raise ValueError("JAR must be a file and data root must be a directory")
        await self._start_argv((os.fspath(java_command), "-jar", str(jar)),
                               root, env, startup_timeout)
        return self

    async def _adopt(self, argv, cwd, env, capture):
        try:
            self._process = await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, env=dict(env) if env is not None else None,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, **_group_options(),
            )
        except Exception:
            self._state = "closed"  # OS reported failure; no handle was created.
            raise ManagedProcessError("Could not start managed process") from None
        self._drainers = [
            _retain(_drain(self._process.stdout, capture[0] if capture else None)),
            _retain(_drain(self._process.stderr, capture[1] if capture else None)),
        ]
        self._wait_task = _retain(self._process.wait())
        if not self._stop_requested:
            self._state = "running"
        if capture is None and self._process.returncode is not None:
            raise ManagedProcessError("Managed process exited during startup")

    async def _start_argv(self, argv, cwd, env, timeout, capture=None) -> None:
        _validate_timeout(timeout)
        if self._state != "new":
            raise ManagedProcessError("Managed process is single-use")
        self._state = "starting"
        self._spawn_task = _retain(self._adopt(argv, cwd, env, capture))
        try:
            await _bounded(self._spawn_task, timeout)
        except asyncio.CancelledError:
            self._request_close(0)
            raise
        except ManagedProcessError:
            self._request_close(0)
            raise
        except Exception:
            self._request_close(0)
            raise ManagedProcessError("Could not start managed process within deadline") from None

    async def wait(self) -> int:
        """Wait for owned exit; cancellation does not cancel the retained reaper."""
        if self._wait_task is None:
            raise ManagedProcessError("Managed process has not started")
        return await asyncio.shield(self._wait_task)

    def _request_close(self, grace: float) -> asyncio.Task:
        self._stop_requested = True
        if self._state != "closed":
            self._state = "stopping"
        if self._close_task is None:
            self._close_task = _retain(self._close_impl(grace))
        return self._close_task

    async def close(self, timeout: float = 5.0) -> None:
        """Bound total caller time, including late spawn and post-kill wait.

        Cancellation/deadline never cancels retained cleanup. A deadline raises
        ManagedProcessError while state stays stopping; repeated close can wait
        again. The first close selects termination grace (half its budget),
        leaving time for kill/reap. No unconfirmed closed verdict.
        """
        _validate_timeout(timeout, allow_zero=True)
        task = self._request_close(timeout / 2)
        if task.done():
            task.result()
            return
        try:
            await _bounded(task, timeout)
        except asyncio.TimeoutError:
            raise ManagedProcessError("Managed process cleanup is still pending") from None

    async def wait_closed(self) -> None:
        """Observe confirmed cleanup; caller must supply its own wait deadline.

        Cancellation never cancels cleanup. This intentionally unbounded observer
        is suitable for a retained runtime lease-release task, not request paths.
        """
        await asyncio.shield(self._request_close(0))

    def _signal(self, kill: bool) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(process.pid, signal.SIGKILL if kill else signal.SIGTERM)
            elif kill:
                process.kill()
            else:
                process.terminate()
        except ProcessLookupError:
            pass
        except OSError:
            raise ManagedProcessError("Could not signal owned process") from None

    async def _close_impl(self, grace: float) -> None:
        if self._spawn_task is not None:
            try:
                await asyncio.shield(self._spawn_task)
            except ManagedProcessError:
                pass
        if self._process is not None:
            if self.alive:
                self._signal(False)
                try:
                    await _bounded(self._wait_task, grace)
                except asyncio.TimeoutError:
                    if self.alive:
                        self._signal(True)
            # Retained OS reaper may be pending indefinitely; caller is bounded.
            await asyncio.shield(self._wait_task)
        for task in self._drainers:
            task.cancel()
        await asyncio.gather(*self._drainers, return_exceptions=True)
        self._state = "closed"


async def check_java_version(
    java_command: str | os.PathLike = "java",
    env: Mapping[str, str] | None = None, timeout: float = 5.0,
) -> int:
    """Check only -version, strictly >=21, using one total caller deadline.

    8 KiB per stream, UTF-8 replacement, no output in errors/logs, no JRE install.
    Failure requests retained cleanup without extending the caller deadline.
    """
    _validate_timeout(timeout)
    owner = ManagedJavaProcess()
    output = (bytearray(), bytearray())
    deadline = asyncio.get_running_loop().time() + timeout

    def remaining():
        return max(0, deadline - asyncio.get_running_loop().time())

    try:
        await owner._start_argv((os.fspath(java_command), "-version"), None,
                               env, remaining(), output)
        code = await _bounded(owner._wait_task, remaining())
        readers = _retain(asyncio.gather(*owner._drainers))
        await _bounded(readers, remaining())
        text = b"\n".join(output).decode("utf-8", errors="replace")
        match = re.search(
            r'^(?:openjdk|java)(?:\s+version)?\s+"?(\d+)(?:\.(\d+))?(?=[.\s"+_-]|$)',
            text, flags=re.MULTILINE | re.IGNORECASE,
        )
        if code != 0 or match is None:
            raise JavaVersionError("Could not determine Java version")
        major = int(match.group(1))
        if major == 1:
            major = int(match.group(2) or 0)
        if major < 21:
            raise JavaVersionError("Standalone requires Java 21 or newer")
        await owner.close(remaining())
        return major
    except asyncio.CancelledError:
        raise
    except JavaVersionError:
        raise
    except Exception:
        raise JavaVersionError("Could not check Java; install Java 21 or newer") from None
    finally:
        owner._request_close(0)
