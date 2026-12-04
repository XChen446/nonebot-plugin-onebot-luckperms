"""Owned-process mechanics only; no real JVM/JAR or REST readiness claims."""
import asyncio
import os
import sys
from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_onebot_luckperms.standalone import process as module
from nonebot_plugin_onebot_luckperms.standalone.process import (
    JavaVersionError, ManagedJavaProcess, ManagedProcessError, check_java_version,
)

_REAL_SPAWN = asyncio.create_subprocess_exec


@pytest.fixture
def paths(tmp_path):
    jar = tmp_path / "verified jar with spaces.jar"
    jar.write_bytes(b"fixture, never executed")
    root = tmp_path / "private root with spaces"
    root.mkdir()
    return jar, root


class FakeProcess:
    def __init__(self):
        self.pid = 123456
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.exited = asyncio.Event()
        self.waiting = asyncio.Event()

    async def wait(self):
        self.waiting.set()
        await self.exited.wait()
        return self.returncode

    def finish(self, code=0):
        self.returncode = code
        self.exited.set()


def controlled_spawn(monkeypatch, code, *, calls=None):
    """Replace Java invocation with a known short local Python script."""
    async def spawn(*argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        return await _REAL_SPAWN(sys.executable, "-c", code, **kwargs)

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)


async def test_argv_cwd_env_and_ownership_without_shell(monkeypatch, paths):
    jar, root = paths
    calls = []
    child = FakeProcess()
    spawn = AsyncMock(return_value=child)
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)
    owner = ManagedJavaProcess()
    executable = "C:/Program Files/Java/bin/java.exe"
    env = {"TOKEN": "private", "PROPOSAL_NONCE": "nonce"}
    assert await owner.start(jar, root, executable, env) is owner
    args, kwargs = spawn.call_args
    assert args == (executable, "-jar", str(jar.resolve()))
    assert kwargs["cwd"] == root.resolve()
    assert kwargs["env"] == env and kwargs["env"] is not env
    assert "shell" not in kwargs and "--docker" not in args
    assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert ("creationflags" if os.name == "nt" else "start_new_session") in kwargs
    assert owner.state == "running" and owner.alive and owner.pid == child.pid
    monkeypatch.setattr(owner, "_signal", lambda kill: (calls.append(kill), child.finish()))
    await owner.close()
    await owner.close()
    assert calls == [False]
    assert owner.state == "closed" and not owner.alive
    assert all(task.done() for task in owner._drainers)
    with pytest.raises(ManagedProcessError, match="single-use"):
        await owner.start(jar, root)


async def test_close_new_and_no_external_pid_api():
    owner = ManagedJavaProcess()
    await owner.close()
    assert owner.state == "closed" and owner.pid is None
    with pytest.raises(TypeError):
        ManagedJavaProcess(pid=42)
    with pytest.raises(ManagedProcessError):
        await owner.wait()


async def test_spawn_failure_is_closed_and_payload_free(monkeypatch, paths):
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(
        side_effect=OSError("TOKEN=secret nonce=secret ENV_KEY"),
    ))
    owner = ManagedJavaProcess()
    with pytest.raises(ManagedProcessError) as error:
        await owner.start(*paths, env={"ENV_KEY": "secret"})
    assert "secret" not in str(error.value) and "ENV_KEY" not in str(error.value)
    assert owner.state == "closed" and not owner.alive


@pytest.mark.parametrize("failure", ["cancel", "timeout"])
async def test_late_spawn_adopted_and_reaped_after_failure(monkeypatch, paths, failure):
    entered, release = asyncio.Event(), asyncio.Event()
    child = FakeProcess()

    async def spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        return child

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)
    owner = ManagedJavaProcess()
    signals = []
    monkeypatch.setattr(owner, "_signal", lambda kill: (signals.append(kill), child.finish()))
    task = asyncio.create_task(owner.start(*paths, startup_timeout=0.01 if failure == "timeout" else 5))
    await entered.wait()
    if failure == "cancel":
        task.cancel()
        task.cancel()
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else ManagedProcessError):
        await asyncio.wait_for(task, 0.5)
    assert owner.state == "stopping" and not owner._spawn_task.done()
    with pytest.raises(ManagedProcessError, match="pending"):
        await owner.close(timeout=0.01)
    assert owner.state == "stopping" and not owner._spawn_task.cancelled()
    with pytest.raises(ManagedProcessError, match="single-use"):
        await owner.start(*paths)
    release.set()
    await asyncio.wait_for(owner.wait_closed(), 0.5)
    assert signals == [False] and owner.state == "closed"
    assert child.exited.is_set() and not owner.alive


async def test_close_cancel_repeatedly_still_reaps_once(monkeypatch, paths):
    child = FakeProcess()
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    owner = await ManagedJavaProcess().start(*paths)
    signals = []
    terminating = asyncio.Event()

    def signal(kill):
        signals.append(kill)
        terminating.set()

    monkeypatch.setattr(owner, "_signal", signal)
    task = asyncio.create_task(owner.close(timeout=10))
    await terminating.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 0.5)
    assert owner.state == "stopping" and not owner._close_task.cancelled()
    child.finish()
    await owner.close()
    assert signals == [False] and owner.state == "closed"
    assert all(task.done() for task in owner._drainers)


async def test_terminate_deadline_escalates_to_kill_and_wait(monkeypatch, paths):
    child = FakeProcess()
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    owner = await ManagedJavaProcess().start(*paths)
    signals = []

    def signal(kill):
        signals.append(kill)
        if kill:
            child.finish(-9)

    monkeypatch.setattr(owner, "_signal", signal)
    await owner.close(timeout=0.05)
    assert signals == [False, True] and owner.returncode == -9
    assert owner.state == "closed"


async def test_real_stdout_stderr_flood_invalid_encoding_no_logging(monkeypatch, paths, caplog):
    controlled_spawn(monkeypatch,
        "import os; chunk=b'\\xffTOKEN=secret nonce=private'*8192; "
        "[(os.write(1,chunk),os.write(2,chunk)) for _ in range(8)]")
    owner = await ManagedJavaProcess().start(*paths)
    assert await asyncio.wait_for(owner.wait(), 10) == 0
    await owner.close()
    assert owner.state == "closed" and not owner.alive
    assert all(task.done() for task in owner._drainers)
    assert "TOKEN" not in caplog.text and "secret" not in caplog.text


async def test_real_living_process_closed_but_unrelated_process_untouched(monkeypatch, paths):
    unrelated = await _REAL_SPAWN(sys.executable, "-c", "import sys; sys.stdin.buffer.read()",
                                 stdin=asyncio.subprocess.PIPE)
    controlled_spawn(monkeypatch, "import threading; threading.Event().wait(60)")
    try:
        owner = await ManagedJavaProcess().start(*paths)
        assert owner.alive  # Not a service-readiness assertion.
        await owner.close(timeout=1)
        assert owner.returncode is not None and owner.state == "closed"
        assert unrelated.returncode is None
    finally:
        unrelated.stdin.close()
        await asyncio.wait_for(unrelated.wait(), 5)


@pytest.mark.parametrize("text,expected", [
    ('openjdk version "21.0.7" 2025-04-15', 21),
    ('java version "22.0.2" 2024-07-16', 22),
    ('openjdk 25.0.1 2025-10-21', 25),
    ('openjdk version "21-ea"', 21),
    ('java version "1.8.0_412"', None),
    ('openjdk version "17.0.12"', None),
    ('garbage 999 secret', None),
    ('not-java version "21.0.1"', None),
    ('openjdk version "21malicious"', None),
])
async def test_java_version_only_controlled_python(monkeypatch, text, expected):
    calls = []
    controlled_spawn(monkeypatch, "import os; os.write(2," + repr(text.encode()) + ")", calls=calls)
    if expected is None:
        with pytest.raises(JavaVersionError) as error:
            await check_java_version("C:/Java With Spaces/java.exe")
        assert text not in str(error.value)
    else:
        assert await check_java_version("C:/Java With Spaces/java.exe") == expected
    assert calls[0][0] == ("C:/Java With Spaces/java.exe", "-version")


async def test_java_missing_and_nonzero_fail_safely(monkeypatch):
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(
        side_effect=FileNotFoundError("TOKEN secret"),
    ))
    with pytest.raises(JavaVersionError) as error:
        await check_java_version("missing")
    assert "secret" not in str(error.value)
    controlled_spawn(monkeypatch, 'import sys; sys.stderr.write(\'openjdk version "21"\'); sys.exit(2)')
    with pytest.raises(JavaVersionError):
        await check_java_version()


async def test_java_check_timeout_reaps_and_capture_bounded(monkeypatch):
    child = FakeProcess()
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    signals = []
    monkeypatch.setattr(ManagedJavaProcess, "_signal", lambda self, kill: (signals.append(kill), child.finish()))
    with pytest.raises(JavaVersionError):
        await check_java_version(timeout=0.01)
    await asyncio.sleep(0)
    assert signals == [False] and child.exited.is_set()
    stream = asyncio.StreamReader()
    stream.feed_data(b"x" * 50000)
    stream.feed_eof()
    captured = bytearray()
    await module._drain(stream, captured)
    assert len(captured) == 8192


async def test_concurrent_second_start_does_not_close_first(monkeypatch, paths):
    child = FakeProcess()
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    owner = await ManagedJavaProcess().start(*paths)
    with pytest.raises(ManagedProcessError):
        await owner.start(*paths)
    assert owner.alive and owner.state == "running"
    monkeypatch.setattr(owner, "_signal", lambda kill: child.finish())
    await owner.close()


async def test_already_exited_spawn_fails_and_closes(monkeypatch, paths):
    child = FakeProcess()
    child.finish(3)
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    owner = ManagedJavaProcess()
    with pytest.raises(ManagedProcessError, match="exited during startup"):
        await owner.start(*paths)
    await owner.wait_closed()
    assert owner.state == "closed" and owner.returncode == 3


async def test_close_during_pending_spawn_reaps_owned_child(monkeypatch, paths):
    entered, release = asyncio.Event(), asyncio.Event()
    child = FakeProcess()

    async def spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        return child

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)
    owner = ManagedJavaProcess()
    monkeypatch.setattr(owner, "_signal", lambda kill: child.finish())
    starter = asyncio.create_task(owner.start(*paths))
    await entered.wait()
    closer = asyncio.create_task(owner.close())
    release.set()
    await asyncio.gather(starter, closer)
    assert owner.state == "closed" and not owner.alive


async def test_java_check_cancel_during_cleanup_propagates_after_reaping(monkeypatch):
    child = FakeProcess()
    child.stdout = asyncio.StreamReader()  # Hold EOF after version exit.
    child.stderr = asyncio.StreamReader()
    child.stdout.feed_data(b'openjdk version "21"')
    child.finish(0)
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    capture_entered = asyncio.Event()
    original_drain = module._drain

    async def observed_drain(stream, capture=None):
        capture_entered.set()
        await original_drain(stream, capture)

    monkeypatch.setattr(module, "_drain", observed_drain)
    task = asyncio.create_task(check_java_version())
    await capture_entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert child.returncode == 0


async def test_java_version_invalid_utf8_and_both_streams_flood(monkeypatch):
    controlled_spawn(monkeypatch,
        "import os; os.write(2,b'openjdk version \\\"21.0.1\\\"\\n\\xff'); "
        "chunk=b'x'*65536; [(os.write(1,chunk),os.write(2,chunk)) for _ in range(8)]")
    assert await asyncio.wait_for(check_java_version(), 10) == 21


async def test_kill_reaper_stuck_caller_bounded_then_confirmed_exit(monkeypatch, paths):
    child = FakeProcess()
    killed = asyncio.Event()
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    owner = await ManagedJavaProcess().start(*paths)
    signals = []

    def signal(kill):
        signals.append(kill)
        if kill:
            killed.set()  # Simulate OS kill returning before wait confirms exit.

    monkeypatch.setattr(owner, "_signal", signal)
    with pytest.raises(ManagedProcessError, match="pending"):
        await asyncio.wait_for(owner.close(timeout=0.02), 0.5)
    await killed.wait()
    assert signals == [False, True]
    assert owner.state == "stopping" and owner.alive
    observer = asyncio.create_task(owner.wait_closed())
    await asyncio.sleep(0)
    observer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await observer
    assert not owner._close_task.cancelled() and not owner._wait_task.cancelled()
    child.finish(-9)
    await asyncio.wait_for(owner.wait_closed(), 0.5)
    assert owner.state == "closed" and not owner.alive


async def test_java_stuck_spawn_total_deadline_and_late_reap(monkeypatch):
    entered, release, reaped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    child = FakeProcess()

    async def spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        return child

    def signal(self, kill):
        child.finish()
        reaped.set()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(ManagedJavaProcess, "_signal", signal)
    task = asyncio.create_task(check_java_version(timeout=0.02))
    await entered.wait()
    with pytest.raises(JavaVersionError):
        await asyncio.wait_for(task, 0.5)
    assert not release.is_set() and not child.exited.is_set()
    release.set()
    await asyncio.wait_for(reaped.wait(), 0.5)
    assert child.exited.is_set()


async def test_background_late_spawn_exception_observed(monkeypatch, paths):
    entered, release = asyncio.Event(), asyncio.Event()

    async def spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        raise OSError("sensitive environment payload")

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)
    owner = ManagedJavaProcess()
    starter = asyncio.create_task(owner.start(*paths, startup_timeout=0.01))
    await entered.wait()
    with pytest.raises(ManagedProcessError):
        await asyncio.wait_for(starter, 0.5)
    release.set()
    await asyncio.wait_for(owner.wait_closed(), 0.5)
    assert owner.state == "closed"
    assert owner._spawn_task.done() and owner._close_task.done()


@pytest.mark.parametrize("bad", [True, False, float("nan"), float("inf"), -1, "5"])
async def test_public_timeout_validation_before_spawn(monkeypatch, paths, bad):
    spawn = AsyncMock()
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)
    owner = ManagedJavaProcess()
    with pytest.raises(ValueError):
        await owner.start(*paths, startup_timeout=bad)
    with pytest.raises(ValueError):
        await owner.close(timeout=bad)
    with pytest.raises(ValueError):
        await check_java_version(timeout=bad)
    spawn.assert_not_called()
    assert owner.state == "new"


async def test_bounded_done_and_cancel_same_tick_never_swallows_cancel():
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    caller = asyncio.create_task(module._bounded(result, 10))
    entered = asyncio.Event()
    loop.call_soon(entered.set)
    await entered.wait()  # caller is suspended on the bounded waiter.
    result.set_result(21)
    caller.cancel()  # Completion and cancellation in the same loop turn.
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert result.result() == 21 and not result.cancelled()
