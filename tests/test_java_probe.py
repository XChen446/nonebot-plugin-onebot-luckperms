"""Public Java property query adapter; mocks only, no real Java or downloads.

Cancelling the caller only abandons its wait. The library's synchronous query
continues in its worker until it returns; tests release every controlled query.
"""
import asyncio
from pathlib import Path
import subprocess
import threading
import traceback
from unittest.mock import AsyncMock, Mock

import pytest

from nonebot_plugin_onebot_luckperms.backend import runtime as backend_runtime
from nonebot_plugin_onebot_luckperms.standalone import process as module
from nonebot_plugin_onebot_luckperms.standalone.process import JavaVersionError, check_java_version


@pytest.fixture
def lookup(monkeypatch):
    query = Mock(return_value="21")
    monkeypatch.setattr(module.java_utilities, "lookup_property", query)
    return query


@pytest.mark.parametrize("value,expected", [("21", 21), ("22", 22), ("25", 25), ("99", 99)])
async def test_specification_version_integer_policy(lookup, value, expected):
    lookup.return_value = value
    assert await check_java_version() == expected
    lookup.assert_called_once_with("java.specification.version", java_executable="java", use_env=False)


@pytest.mark.parametrize("value", [
    None, "", "1.8", "8", "17", "20", "21.0.1", "21-ea", "21malicious",
    " 21", "21\n", "+21", "-21", "２１", "²¹", 21, True, b"21", "TOKEN=private",
])
async def test_missing_unsupported_or_malformed_property_fails_statically(lookup, value, caplog):
    lookup.return_value = value
    with pytest.raises(JavaVersionError) as error:
        await check_java_version()
    expected = ("Standalone requires Java 21 or newer" if value in ("8", "17", "20")
                else "Could not determine Java version")
    assert str(error.value) == expected
    if value in ('8', '17', '20'):
        from nonebot_plugin_onebot_luckperms.faults import Fault
        assert error.value.fault == Fault('compatibility', 'java_probe', 'java')
    assert "TOKEN" not in caplog.text and "private" not in caplog.text


@pytest.mark.parametrize("failure", [
    FileNotFoundError("TOKEN=private missing Java"),
    OSError("GITHUB_TOKEN=private"),
    subprocess.CalledProcessError(2, ["secret-java"], output=b"TOKEN=private", stderr=b"private"),
    RuntimeError("private query failure"),
])
async def test_lookup_exceptions_including_nonzero_exit_have_no_payload(lookup, failure, caplog):
    lookup.side_effect = failure
    with pytest.raises(JavaVersionError) as error:
        await check_java_version("secret-java")
    assert str(error.value) == "Could not determine Java version"
    assert error.value.__cause__ is None and error.value.__suppress_context__
    rendered = "".join(traceback.format_exception_only(type(error.value), error.value))
    assert "private" not in rendered + caplog.text and "secret-java" not in rendered + caplog.text


@pytest.mark.parametrize("path_type", [str, Path])
async def test_explicit_executable_with_spaces_uses_public_lookup_in_worker(lookup, path_type):
    loop_thread = threading.get_ident()
    worker_threads = []

    def query(*args, **kwargs):
        worker_threads.append(threading.get_ident())
        return "25"

    lookup.side_effect = query
    executable = path_type("C:/Java With Spaces/bin/java.exe")
    assert await check_java_version(executable) == 25
    lookup.assert_called_once_with(
        "java.specification.version", java_executable=str(executable), use_env=False,
    )
    assert len(worker_threads) == 1 and worker_threads[0] != loop_thread


async def test_mock_property_query_does_not_start_owner_or_mutate_hot_backend(lookup, monkeypatch):
    backend = backend_runtime.get_backend()
    pending = set(module._PENDING)
    owner = Mock(side_effect=AssertionError("property query must not own a Standalone process"))
    spawn = AsyncMock(side_effect=AssertionError("mock query must not spawn Java"))
    monkeypatch.setattr(module, "ManagedJavaProcess", owner)
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)
    assert await check_java_version() == 21
    owner.assert_not_called()
    spawn.assert_not_called()
    assert backend_runtime.get_backend() is backend
    assert module._PENDING == pending


@pytest.mark.parametrize("cancel", [False, True], ids=["cooperative-result", "cancel-wait-only"])
async def test_blocked_lookup_keeps_loop_cooperative_and_cancel_does_not_stop_worker(monkeypatch, cancel):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release, finished = threading.Event(), threading.Event()
    worker_threads = []

    def query(*args, **kwargs):
        worker_threads.append(threading.get_ident())
        loop.call_soon_threadsafe(entered.set)
        try:
            if not release.wait(5):
                raise AssertionError("controlled test query was not released")
            return "25"
        finally:
            finished.set()

    lookup = Mock(side_effect=query)
    monkeypatch.setattr(module.java_utilities, "lookup_property", lookup)
    task = asyncio.create_task(check_java_version())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        heartbeat = asyncio.Event()
        loop.call_soon(heartbeat.set)
        await asyncio.wait_for(heartbeat.wait(), 1)
        assert not task.done() and not finished.is_set()
        assert len(worker_threads) == 1 and worker_threads[0] != threading.get_ident()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert not release.is_set() and not finished.is_set()  # No worker/JVM kill promise.
        else:
            release.set()
            assert await asyncio.wait_for(task, 1) == 25
        lookup.assert_called_once_with(
            "java.specification.version", java_executable="java", use_env=False,
        )
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if worker_threads:
            assert await asyncio.to_thread(finished.wait, 2)  # Join query completion, not executor lifecycle.


@pytest.mark.parametrize("kwargs", [{"env": {}}, {"timeout": 0.01}])
async def test_probe_env_and_timeout_parameters_are_removed(lookup, kwargs):
    with pytest.raises(TypeError):
        await check_java_version(**kwargs)
    lookup.assert_not_called()
