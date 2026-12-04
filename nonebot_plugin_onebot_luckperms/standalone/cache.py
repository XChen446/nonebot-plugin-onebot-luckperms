"""Content-addressed JAR cache with async + cross-process OS locks.

The pin is the authority, never a cache sidecar. Every hit is rehashed. Only a
fully verified attempt replaces the published file, even after corruption.
Static symlink/reparse ancestors are rejected. This is not a defense against a
same-user adversary replacing path components concurrently; use a private root.
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import stat
import tempfile
import weakref
from pathlib import Path
from typing import TYPE_CHECKING

from .download import ArtifactError, download_artifact, validate_pin

if TYPE_CHECKING:
    from .versions import ArtifactPin

_LOCKS = weakref.WeakValueDictionary()


def _async_lock(path):
    key = (asyncio.get_running_loop(), str(path.resolve()))
    lock = _LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[key] = lock
    return lock


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _validate_cache_directory(path):
    # absolute() is lexical; resolve() would hide an existing linked ancestor.
    path = Path(path).absolute()
    for component in reversed((path, *path.parents)):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ArtifactError("linked or invalid artifact cache directory")


def _regular_open(path, *, writable=False):
    _validate_cache_directory(path.parent)
    flags = (os.O_RDWR if writable else os.O_RDONLY) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    before = path.lstat()
    if _is_link(before) or not stat.S_ISREG(before.st_mode):
        raise ArtifactError("cache entry is not a regular file")
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        after = path.lstat()
        if (_is_link(after) or not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != (after.st_dev, after.st_ino)):
            raise ArtifactError("cache entry changed while opening")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


async def verify_cached_artifact(path: Path, pin: ArtifactPin) -> bool:
    """Bounded regular-file validation. Metadata and filename alone mean nothing."""
    validate_pin(pin)
    try:
        with _regular_open(Path(path)) as file:
            if os.fstat(file.fileno()).st_size != pin.size:
                return False
            digest, count = hashlib.sha256(), 0
            while chunk := file.read(64 * 1024):
                count += len(chunk)
                if count > pin.size:
                    return False
                digest.update(chunk)
                await asyncio.sleep(0)
            return count == pin.size and digest.hexdigest() == pin.sha256
    except (OSError, ArtifactError):
        return False


class _ProcessLock:
    def __init__(self, path):
        self.path, self.file, self.locked = path, None, False

    async def __aenter__(self):
        _validate_cache_directory(self.path.parent)
        try:
            before = self.path.lstat()
        except FileNotFoundError:
            before = None
        if before is not None and (_is_link(before) or not stat.S_ISREG(before.st_mode)):
            raise ArtifactError("invalid cache lock file")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        self.file = os.fdopen(fd, "r+b", buffering=0)
        try:
            opened = os.fstat(fd)
            after = self.path.lstat()
            if (_is_link(after) or not stat.S_ISREG(opened.st_mode)
                    or (opened.st_dev, opened.st_ino) != (after.st_dev, after.st_ino)):
                raise ArtifactError("invalid cache lock file")
            # Both OS lock APIs can lock beyond EOF. Initialize byte zero only
            # AFTER ownership: pre-lock size-check/write races with another
            # process taking the Windows byte-range lock and raises EACCES.
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        self.file.seek(0)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.locked = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    await asyncio.sleep(0.05)
            if os.fstat(fd).st_size == 0:
                self.file.seek(0)
                self.file.write(b"\0")
            return self
        except BaseException:
            self.file.close()  # Closing also releases any acquired OS lock.
            self.file = None
            self.locked = False
            raise

    async def __aexit__(self, *exc):
        try:
            if self.locked:
                if os.name == "nt":
                    import msvcrt
                    self.file.seek(0)
                    msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.locked = False
            if self.file is not None:
                self.file.close()
                self.file = None
        # Never unlink a lock: another process may already hold its inode.


def _sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


async def _ensure(pin, root, timeout):
    _validate_cache_directory(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _validate_cache_directory(root)
    target = root / (pin.sha256 + ".jar")
    lock = _async_lock(target)
    async with lock:
        async with _ProcessLock(root / (pin.sha256 + ".lock")):
            if await verify_cached_artifact(target, pin):
                return target
            fd, name = tempfile.mkstemp(prefix=".attempt-", dir=root)
            os.close(fd)
            attempt = Path(name)
            try:
                await download_artifact(pin, attempt, timeout=timeout)
                if not await verify_cached_artifact(attempt, pin):
                    raise ArtifactError("downloaded cache artifact failed validation")
                with _regular_open(attempt, writable=True) as file:
                    os.fsync(file.fileno())
                os.replace(attempt, target)
                _sync_directory(root)
                return target
            finally:
                attempt.unlink(missing_ok=True)


async def ensure_cached_artifact(pin: ArtifactPin, cache_dir: Path, *, timeout: float = 120.0) -> Path:
    """Resolve only verified bytes, with one deadline including both lock waits."""
    validate_pin(pin)
    if not isinstance(timeout, (int, float)) or not 0 < timeout <= 3600:
        raise ValueError("artifact timeout must be within (0, 3600]")
    return await asyncio.wait_for(_ensure(pin, Path(cache_dir), timeout), timeout=timeout)
