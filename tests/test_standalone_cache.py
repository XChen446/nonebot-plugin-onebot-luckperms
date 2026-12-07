"""Cache hit integrity, atomic failure, cancellation and real OS process locks."""
import asyncio
import hashlib
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from nonebot_plugin_onebot_luckperms.standalone import cache
from nonebot_plugin_onebot_luckperms.standalone.download import ArtifactError
from tests.cancellation import assert_original_cancellation, observe_cancellation
from tests.test_standalone_download import artifact, JAR


async def test_cache_content_addressed_rehash_each_hit(monkeypatch, tmp_path):
    pin, *_ = artifact()
    calls = []
    async def download(pin, path, **kwargs):
        calls.append(path)
        path.write_bytes(JAR)
    monkeypatch.setattr(cache, "download_artifact", download)
    target = await cache.ensure_cached_artifact(pin, tmp_path)
    assert target.name == pin.sha256 + ".jar"
    assert await cache.ensure_cached_artifact(pin, tmp_path) == target
    assert len(calls) == 1
    target.write_bytes(b"x" * pin.size)
    # Forged sidecar cannot bless altered bytes.
    (tmp_path / (pin.sha256 + ".json")).write_text('{"valid":true}')
    assert await cache.ensure_cached_artifact(pin, tmp_path) == target
    assert len(calls) == 2
    assert target.read_bytes() == JAR


async def test_corrupt_cache_download_failure_preserves_old(monkeypatch, tmp_path):
    pin, *_ = artifact()
    target = tmp_path / (pin.sha256 + ".jar")
    target.write_bytes(b"old-complete")
    async def fail(pin, path, **kwargs):
        path.write_bytes(b"partial")
        raise ArtifactError("failure")
    monkeypatch.setattr(cache, "download_artifact", fail)
    with pytest.raises(ArtifactError):
        await cache.ensure_cached_artifact(pin, tmp_path)
    assert target.read_bytes() == b"old-complete"
    assert not list(tmp_path.glob(".attempt-*"))


async def test_bad_downloader_cannot_publish(monkeypatch, tmp_path):
    pin, *_ = artifact()
    async def wrong(pin, path, **kwargs):
        path.write_bytes(b"wrong")
    monkeypatch.setattr(cache, "download_artifact", wrong)
    with pytest.raises(ArtifactError, match="failed validation"):
        await cache.ensure_cached_artifact(pin, tmp_path)
    assert not list(tmp_path.glob("*.jar"))


async def test_async_concurrency_one_download(monkeypatch, tmp_path):
    pin, *_ = artifact()
    calls = []
    async def download(pin, path, **kwargs):
        calls.append(path)
        await asyncio.sleep(0.02)
        path.write_bytes(JAR)
    monkeypatch.setattr(cache, "download_artifact", download)
    targets = await asyncio.gather(*(cache.ensure_cached_artifact(pin, tmp_path) for _ in range(10)))
    assert len(set(targets)) == len(calls) == 1
    assert not list(tmp_path.glob(".attempt-*"))


async def test_cancel_attempt_only_and_release_locks(monkeypatch, tmp_path):
    pin, *_ = artifact()
    entered = asyncio.Event()
    unrelated = tmp_path / ".attempt-other-owner"
    unrelated.write_bytes(b"other")
    async def stuck(pin, path, **kwargs):
        path.write_bytes(b"partial")
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(cache, "download_artifact", stuck)
    observed = []
    task = asyncio.create_task(observe_cancellation(cache.ensure_cached_artifact(pin, tmp_path), observed))
    await entered.wait()
    task.cancel("user cancelled held cache lock")
    with pytest.raises(asyncio.CancelledError) as error:
        await task
    assert task.cancelled()
    assert_original_cancellation(observed, error.value, "user cancelled held cache lock")
    assert unrelated.read_bytes() == b"other"
    assert list(tmp_path.glob(".attempt-*")) == [unrelated]
    async def valid(pin, path, **kwargs):
        path.write_bytes(JAR)
    monkeypatch.setattr(cache, "download_artifact", valid)
    assert (await cache.ensure_cached_artifact(pin, tmp_path)).read_bytes() == JAR


async def test_async_lock_wait_no_timer_cancel_then_success(monkeypatch, tmp_path):
    pin, *_ = artifact()
    target = tmp_path / (pin.sha256 + ".jar")
    lock = cache._async_lock(target)
    calls = []
    async def download(pin, path, **kwargs):
        calls.append(path)
        path.write_bytes(JAR)
    async def forbidden(*args, **kwargs):
        pytest.fail("cache lock waits must not create a timeout wrapper")
    monkeypatch.setattr(cache, "download_artifact", download)
    monkeypatch.setattr(cache.asyncio, "wait_for", forbidden)
    async with lock:
        waiter = asyncio.create_task(cache.ensure_cached_artifact(pin, tmp_path))
        await asyncio.sleep(0.02)
        assert not waiter.done() and not calls
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert lock.locked()  # Cancelling a waiter must not release the holder.
    assert not list(tmp_path.glob(".attempt-*"))
    assert (await cache.ensure_cached_artifact(pin, tmp_path)).read_bytes() == JAR
    assert len(calls) == 1 and not lock.locked()


async def test_process_lock_wait_cancel_and_release(tmp_path):
    lockpath = tmp_path / "artifact.lock"
    async with cache._ProcessLock(lockpath):
        contender = cache._ProcessLock(lockpath)
        observed = []
        waiter = asyncio.create_task(observe_cancellation(contender.__aenter__(), observed))
        await asyncio.sleep(0.08)
        assert not waiter.done()
        waiter.cancel("user cancelled process lock wait")
        with pytest.raises(asyncio.CancelledError) as error:
            await waiter
        assert waiter.cancelled()
        assert_original_cancellation(observed, error.value, "user cancelled process lock wait")
        assert contender.file is None and not contender.locked
    async with cache._ProcessLock(lockpath):
        pass
    assert lockpath.exists()


async def test_empty_lock_initialization_race(monkeypatch, tmp_path):
    # A contender can observe size zero, then another process initializes and
    # locks byte zero before the contender writes. Never write before ownership.
    from types import SimpleNamespace
    lockpath = tmp_path / "race.lock"
    async with cache._ProcessLock(lockpath):
        original = os.fstat
        def stale_size(fd):
            info = original(fd)
            return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev,
                                   st_ino=info.st_ino, st_size=0)
        monkeypatch.setattr(cache.os, "fstat", stale_size)
        contender = cache._ProcessLock(lockpath)
        observed = []
        waiter = asyncio.create_task(observe_cancellation(contender.__aenter__(), observed))
        await asyncio.sleep(0.08)
        assert not waiter.done()
        waiter.cancel("user cancelled empty lock contender")
        with pytest.raises(asyncio.CancelledError) as error:
            await waiter
        assert waiter.cancelled()
        assert_original_cancellation(observed, error.value, "user cancelled empty lock contender")
        assert contender.file is None and not contender.locked


async def test_symlink_cache_not_trusted(monkeypatch, tmp_path):
    pin, *_ = artifact()
    other = tmp_path / "other.jar"
    other.write_bytes(JAR)
    target = tmp_path / (pin.sha256 + ".jar")
    try:
        target.symlink_to(other)
    except OSError:
        pytest.skip("OS does not permit local test symlinks")
    assert not await cache.verify_cached_artifact(target, pin)
    async def download(pin, path, **kwargs):
        path.write_bytes(JAR)
    monkeypatch.setattr(cache, "download_artifact", download)
    await cache.ensure_cached_artifact(pin, tmp_path)
    assert not target.is_symlink() and other.read_bytes() == JAR


async def test_linked_ancestor_rejected_before_creation(monkeypatch, tmp_path):
    pin, *_ = artifact()
    actual = tmp_path / "actual"
    actual.mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip("OS does not permit local test symlinks")
    async def forbidden(*args, **kwargs):
        pytest.fail("linked cache path must never download")
    monkeypatch.setattr(cache, "download_artifact", forbidden)
    with pytest.raises(ArtifactError, match="directory"):
        await cache.ensure_cached_artifact(pin, linked / "new-cache")
    assert not list(actual.iterdir())
    cached = actual / (pin.sha256 + ".jar")
    cached.write_bytes(JAR)
    assert not await cache.verify_cached_artifact(linked / cached.name, pin)
    with pytest.raises(ArtifactError, match="directory"):
        async with cache._ProcessLock(linked / "artifact.lock"):
            pass


async def test_reparse_regular_entry_and_lock_rejected(monkeypatch, tmp_path):
    from types import SimpleNamespace
    pin, *_ = artifact()
    target = tmp_path / (pin.sha256 + ".jar")
    target.write_bytes(JAR)
    lock = tmp_path / "artifact.lock"
    lock.write_bytes(b"unchanged")
    original = Path.lstat
    def reparse(path):
        info = original(path)
        if path in (target, lock):
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
        return info
    monkeypatch.setattr(Path, "lstat", reparse)
    assert not await cache.verify_cached_artifact(target, pin)
    with pytest.raises(ArtifactError, match="lock"):
        async with cache._ProcessLock(lock):
            pass
    assert lock.read_bytes() == b"unchanged"


async def test_size_bound_and_artifact_pair_failure(monkeypatch, tmp_path):
    pin, *_ = artifact()
    other = replace(pin, sha256=hashlib.sha256(b"other").hexdigest())
    async def download(p, path, **kwargs):
        if p == other:
            raise ArtifactError("second artifact failed")
        path.write_bytes(JAR)
    monkeypatch.setattr(cache, "download_artifact", download)
    first = await cache.ensure_cached_artifact(pin, tmp_path)
    with pytest.raises(ArtifactError):
        await cache.ensure_cached_artifact(other, tmp_path)
    assert first.read_bytes() == JAR
    first.write_bytes(JAR + b"x")
    assert not await cache.verify_cached_artifact(first, pin)


# Import only this source package in children, without running the NoneBot plugin
# initializer or touching localstore/user caches. All IPC/files stay in tmp_path.
_CHILD = r'''
import asyncio, hashlib, pathlib, sys, types, traceback
# Bound retained diagnostics without PIPE deadlock or suppressed exceptions.
def report_error(kind, value, trace):
    sys.stderr.write(''.join(traceback.format_exception(kind, value, trace))[-8192:])
sys.excepthook = report_error
source, root = map(pathlib.Path, sys.argv[1:3])
package = types.ModuleType("nonebot_plugin_onebot_luckperms")
package.__path__ = [str(source / "nonebot_plugin_onebot_luckperms")]
sys.modules[package.__name__] = package
standalone = types.ModuleType(package.__name__ + ".standalone")
standalone.__path__ = [str(source / "nonebot_plugin_onebot_luckperms" / "standalone")]
sys.modules[standalone.__name__] = standalone
from nonebot_plugin_onebot_luckperms.standalone import cache
from nonebot_plugin_onebot_luckperms.standalone.versions import ArtifactPin
body = b"fake-pinned-jar"
pin = ArtifactPin("ghcr.io", "luckperms/luckperms", *("sha256:" + "a"*64 for _ in range(3)), 1, "opt/luckperms/luckperms-standalone.jar", hashlib.sha256(body).hexdigest(), len(body))
async def download(pin, path, **kwargs):
    with (root / "downloads").open("ab") as log: log.write(b"download\n")
    await asyncio.sleep(0.15)
    path.write_bytes(body)
cache.download_artifact = download
asyncio.run(cache.ensure_cached_artifact(pin, root))
'''


async def test_concurrent_processes_one_publish(tmp_path):
    source = Path(__file__).resolve().parents[1]
    diagnostics = [tmp_path / f"child-{i}.stderr" for i in range(3)]
    streams = [path.open("wb") for path in diagnostics]
    processes = []
    try:
        for stream in streams:
            processes.append(subprocess.Popen([sys.executable, "-c", _CHILD, str(source), str(tmp_path)],
                                              stdout=subprocess.DEVNULL, stderr=stream))
        exits = await asyncio.gather(*(asyncio.to_thread(p.wait, 15) for p in processes))
        errors = [path.read_bytes()[-8192:].decode("utf-8", "replace") for path in diagnostics]
        assert exits == [0, 0, 0], errors
        assert (tmp_path / "downloads").read_bytes() == b"download\n"
        pin, *_ = artifact()
        assert (tmp_path / (pin.sha256 + ".jar")).read_bytes() == JAR
        assert not list(tmp_path.glob(".attempt-*"))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        for stream in streams:
            stream.close()


async def test_cache_public_interface_has_no_timeout(tmp_path):
    pin, *_ = artifact()
    with pytest.raises(TypeError, match="timeout"):
        await cache.ensure_cached_artifact(pin, tmp_path, timeout=240)
    assert not list(tmp_path.iterdir())


async def test_cache_default_waits_long_verification_without_timer(monkeypatch, tmp_path):
    pin, *_ = artifact()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def download(pin, path, **kwargs):
        calls.append(path)
        entered.set()
        await release.wait()
        path.write_bytes(JAR)
    async def forbidden(*args, **kwargs):
        pytest.fail("cache default must not create a deadline")
    monkeypatch.setattr(cache, "download_artifact", download)
    monkeypatch.setattr(asyncio, "wait_for", forbidden)
    task = asyncio.create_task(cache.ensure_cached_artifact(pin, tmp_path))
    await entered.wait()
    await asyncio.sleep(0.02)
    assert not task.done()
    release.set()
    target = await task
    assert target.read_bytes() == JAR and len(calls) == 1
    assert not list(tmp_path.glob(".attempt-*"))


async def test_cache_cancel_at_final_fsync_no_publish_releases_locks(monkeypatch, tmp_path):
    pin, *_ = artifact()
    target = tmp_path / (pin.sha256 + ".jar")
    target.write_bytes(b"OLD")
    unrelated = tmp_path / ".attempt-other-owner"
    unrelated.write_bytes(b"OTHER")
    async def download(pin, path, **kwargs):
        path.write_bytes(JAR)
    monkeypatch.setattr(cache, "download_artifact", download)
    original_fsync = cache.os.fsync
    synced = []
    def cancel_at_fsync(fd):
        original_fsync(fd)
        synced.append(fd)
        asyncio.current_task().cancel("keep")
    monkeypatch.setattr(cache.os, "fsync", cancel_at_fsync)
    observed = []
    task = asyncio.create_task(observe_cancellation(cache.ensure_cached_artifact(pin, tmp_path), observed))
    with pytest.raises(asyncio.CancelledError) as error:
        await task
    assert task.cancelled()
    assert_original_cancellation(observed, error.value, "keep")
    assert len(synced) == 1
    assert target.read_bytes() == b"OLD" and unrelated.read_bytes() == b"OTHER"
    assert list(tmp_path.glob(".attempt-*")) == [unrelated]
    assert not cache._async_lock(target).locked()
    async with cache._ProcessLock(tmp_path / (pin.sha256 + ".lock")):
        pass
    monkeypatch.setattr(cache.os, "fsync", original_fsync)
    assert (await cache.ensure_cached_artifact(pin, tmp_path)).read_bytes() == JAR
