"""Explicit owned Standalone lifecycle, with no import/constructor startup I/O."""
from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import sys
import tempfile

import aiohttp

from nonebot.log import logger

from .cache import ensure_cached_artifact
from .loader import ensure_bridge_resource
from .process import ManagedJavaProcess, check_java_version
from .versions import bridge_source, resolve_version
from .discover import DiscoveryError, is_latest, resolve_latest_async
from ..faults import Fault
from .retry import cleanup_call, report_failure


_PENDING_CLEANUP: set[asyncio.Task] = set()


def _retain_cleanup(coroutine, *, resource="observer"):
    task = asyncio.create_task(coroutine)
    _PENDING_CLEANUP.add(task)
    def settled(done):
        _PENDING_CLEANUP.discard(done)
        if not done.cancelled():
            error = done.exception()
            if error is not None:
                report_failure(error, "cleanup", "lifecycle", resource)
    task.add_done_callback(settled)
    return task


class ManagedStandaloneError(RuntimeError):
    """Payload-free managed-service failure."""
    def __init__(self, message, *, fault=None):
        super().__init__(message)
        self.fault = fault


class _ManagedNotReady(ManagedStandaloneError):
    """Internal health status signal; only startup readiness may retry it."""
    def __init__(self, status: int, endpoint: str):
        self.status = status
        self.endpoint = endpoint
        # Never include response bodies, credentials or arbitrary request URLs.
        super().__init__(f"Managed health is not ready (HTTP {status}, {endpoint})", fault=Fault("http", "health", "lifecycle", status=status))


def _reject_links(path: Path) -> None:
    for part in (path, *path.parents):
        try:
            metadata = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise ManagedStandaloneError("Managed paths must not contain symlinks or reparse points")


def _private_directory(path: Path) -> None:
    _reject_links(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    _reject_links(path)
    if not path.is_dir():
        raise ManagedStandaloneError("Managed path must be a private directory")
    path.chmod(0o700)


def _atomic_write(path: Path, content: bytes) -> None:
    _reject_links(path)
    if path.exists() and not path.is_file():
        raise ManagedStandaloneError("Managed output must be a regular file")
    fd, temporary = tempfile.mkstemp(prefix=".managed-", dir=path.parent)
    published = False
    try:
        stream = os.fdopen(fd, "wb")
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        finally:
            cleanup_call(stream.close, primary=sys.exc_info()[1], source="lifecycle", resource="output")
        os.replace(temporary, path)
        published = True
    finally:
        cleanup_call(lambda: Path(temporary).unlink(missing_ok=True), primary=sys.exc_info()[1], source="lifecycle", resource="artifact", confirmed=published)


class _DataLease:
    """Whole-process nonblocking OS lock; persistent inode must never be unlinked."""
    def __init__(self, path: Path):
        self.path = path
        self.file = None
        self.locked = False

    async def acquire(self) -> None:
        _reject_links(self.path)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
        self.file = os.fdopen(fd, "r+b", buffering=0)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ManagedStandaloneError("Invalid managed data lease")
            # OS locks may cover byte zero beyond EOF. Take ownership before
            # initializing it: a stale size-zero observation followed by a write
            # can race another Windows owner and fail with pre-lock EACCES.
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
        except BaseException:
            cleanup_call(self.release, primary=sys.exc_info()[1], source="lifecycle", resource="lease")
            raise

    def release(self) -> None:
        if self.file is None:
            return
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
            cleanup_call(self.file.close, primary=sys.exc_info()[1], source="lifecycle", resource="lease")
            if self.file.closed:
                self.file = None
                self.locked = False


def _ports() -> tuple[int, int]:
    # Keep both reservations until both numbers are selected. Close before spawn;
    # authenticated readiness (fresh secret per instance) detects a stolen port.
    with socket.socket() as rest, socket.socket() as bridge:
        rest.bind(("127.0.0.1", 0))
        bridge.bind(("127.0.0.1", 0))
        return rest.getsockname()[1], bridge.getsockname()[1]


def _json_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError
        value[key] = item
    return value


class ManagedStandalone:
    """Single-use managed owner; external mode is selected by the root factory.

    ``data_dir`` is the working root: official Standalone uses its nested data/.
    Caller supplies localstore defaults explicitly. Constructors read no files,
    bind no ports, generate no secrets, and consult no NoneBot/global driver.
    First boot may download the official engine's libraries; never uses Docker.
    """
    def __init__(self, config, cache_dir=None, data_dir=None):
        self.config = config.model_copy(deep=True) if hasattr(config, "model_copy") else config.copy(deep=True)
        if not data_dir:
            raise ValueError("Managed data_dir must be supplied explicitly")
        self.data_dir = Path(os.path.abspath(os.fspath(data_dir)))
        self.cache_dir = Path(os.path.abspath(os.fspath(cache_dir))) if cache_dir else self.data_dir / "cache"
        self._phase = "validate"
        self.fault = None
        self.completed_steps = ()
        self._state = "new"
        self._process = None
        self._lease = None
        self._starting_task = None
        self._lease_observer = None
        self._startup_observer = None
        self._close_requested = False
        self._close_lock = asyncio.Lock()
        self._rest_url = self._bridge_url = self._rest_key = self._bridge_key = None
        # The editor bridge is optional. These record why it is absent or
        # degraded so the reason stays visible instead of vanishing.
        self.bridge_fault = None
        self.bridge_degraded = False
        self.bridge_installed = False

    @property
    def state(self):
        return self._state

    def _ready(self, value):
        if self._state != "ready" or self._process is None or not self._process.alive:
            raise ManagedStandaloneError("Managed service is not ready")
        return value

    @property
    def rest_url(self):
        return self._ready(self._rest_url)

    @property
    def rest_api_key(self):
        return self._ready(self._rest_key)

    @property
    def bridge_url(self):
        return self._ready(self._bridge_url)

    @property
    def bridge_key(self):
        return self._ready(self._bridge_key)

    async def start(self):
        if self._state == "ready":
            self._ready(None)
            return self
        if self._state != "new":
            raise ManagedStandaloneError("Managed service is single-use or already starting")
        # Pure offline selector check precedes resource reads, Java and directory I/O.
        # `latest` is the one selector that needs the network: it means the newest
        # upstream release, so it resolves live instead of through the reviewed map.
        try:
            if is_latest(self.config.oblp_standalone_version):
                spec = await resolve_latest_async(self.data_dir,
                                                  mirror=self.config.oblp_artifact_mirror)
            else:
                spec = resolve_version(self.config.oblp_standalone_version)
        except (ValueError, DiscoveryError) as error:
            error.fault = Fault("compatibility", "validate", "lifecycle")
            self.fault = report_failure(error, "validate", "lifecycle", "service")
            raise
        self._state = "starting"
        self._starting_task = asyncio.current_task()
        try:
            await self._start(spec)
            if self._close_requested:
                raise ManagedStandaloneError("Managed service close was requested during startup")
            self._state = "ready"
            return self
        except BaseException as primary:
            self.fault = report_failure(primary, self._phase, "lifecycle", "service")
            if isinstance(primary, Exception) and self.fault is not None:
                primary.fault = self.fault
            self._state = "failed"
            try:
                await self._cleanup()
            except BaseException as error:
                report_failure(error, "cleanup", "lifecycle", "service")
                # Never replace the original provisioning/cancellation failure.
                pass
            raise
        finally:
            self._starting_task = None

    async def _start(self, spec):
        self._phase = "download"
        # The editor bridge is one capability area, not the backend: it carries
        # /health and the four /v1/editor endpoints, and all of them live in one
        # extension. A version with no published bridge — the normal case right
        # after `latest` picks a new upstream release — must still provision
        # Standalone and REST. Record the fault instead of swallowing it.
        bridge = None
        # A version discovered through `latest` has no bridge build of its own.
        # Borrow the newest reviewed bridge and run it degraded; a reviewed
        # version always keeps its exact bridge, never another one.
        bridge_version, self.bridge_degraded = bridge_source(spec.version)
        try:
            if bridge_version is None:
                raise ManagedStandaloneError("No bridge build available for this version",
                                             fault=Fault("compatibility", "download", "artifact"))
            bridge = await ensure_bridge_resource(bridge_version, self.cache_dir)
        except Exception as error:
            # Degrading is intended: a backend without an editor is still usable.
            # The resource name must come from report_failure's vocabulary, or it
            # is silently reported as "observer" and the cause disappears.
            self.bridge_fault = report_failure(error, "download", "artifact", "bridge")
        self.completed_steps += ("download",)
        self._phase = "java_probe"
        await check_java_version(self.config.oblp_java_command)
        self.completed_steps += ("java_probe",)
        self._phase = "cache"
        _private_directory(self.data_dir)
        self._lease = _DataLease(self.data_dir / ".managed.lock")
        await asyncio.wait_for(self._lease.acquire(), self.config.oblp_standalone_startup_timeout)
        data = self.data_dir / "data"
        _private_directory(data)
        marker = self.data_dir / ".managed-version"
        _reject_links(marker)
        if marker.exists():
            if not marker.is_file() or marker.stat().st_size > 128 or marker.read_text("ascii") != spec.version:
                raise ManagedStandaloneError("Managed data directory belongs to another version", fault=Fault("compatibility", "cache", "lifecycle"))
        else:
            if any(data.iterdir()):
                raise ManagedStandaloneError("Refusing to adopt existing unmarked LuckPerms data")
            # Claim the empty directory while leased, before any provisioned files.
            # This records version ownership, NOT installation or readiness. A
            # cancelled/failed download can then be retried by a new owner safely.
            _atomic_write(marker, spec.version.encode("ascii"))
        extensions = data / "extensions"
        _private_directory(extensions)
        # Only the REST extension and bridge jars belong here. A bridge left by an
        # earlier run stays acceptable even when this run skipped provisioning.
        allowed = {"luckperms-rest-api-v1.jar"}
        if bridge is not None:
            allowed.add(bridge.filename)
        def _permitted(name):
            return name in allowed or (name.startswith("editor-bridge-lp-") and name.endswith(".jar"))
        if any(not _permitted(p.name) or p.is_symlink() or not p.is_file() for p in extensions.iterdir()):
            raise ManagedStandaloneError("Unknown files in managed extensions directory", fault=Fault("integrity", "validate", "artifact"))
        _private_directory(self.cache_dir)
        self._phase = "download"
        standalone = await ensure_cached_artifact(spec.standalone, self.cache_dir,
                                                  mirror=self.config.oblp_artifact_mirror)
        rest = await ensure_cached_artifact(spec.rest, self.cache_dir,
                                            mirror=self.config.oblp_artifact_mirror)
        # Cache validation is authoritative; rehash bytes immediately before publish.
        self._phase = "validate"
        raw = rest.read_bytes()
        if len(raw) != spec.rest.size or hashlib.sha256(raw).hexdigest() != spec.rest.sha256:
            raise ManagedStandaloneError("REST extension changed after cache validation", fault=Fault("integrity", "validate", "artifact"))
        _atomic_write(extensions / "luckperms-rest-api-v1.jar", raw)
        rest_port, bridge_port = _ports()
        self._rest_url = f"http://127.0.0.1:{rest_port}"
        self._rest_key = secrets.token_urlsafe(32)
        if bridge is not None:
            _atomic_write(extensions / bridge.filename, bridge.content)
        # The editor endpoint is always wired up, even with no extension to serve
        # it. A caller still issues its request; a missing or degraded bridge
        # shows up in the result it gets back, not in whether the call happens.
        self._bridge_url = f"http://127.0.0.1:{bridge_port}"
        self._bridge_key = secrets.token_urlsafe(32)
        self.bridge_installed = bridge is not None
        env = os.environ.copy()
        # GitHub credentials are for Python's fixed-origin download requests,
        # never for the Java engine or its external editor transports.
        env.pop("GH_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        env.update({
            "LUCKPERMS_STORAGE_METHOD": "h2",
            "LUCKPERMS_REST_AUTH": "true", "LUCKPERMS_REST_AUTH_KEYS": self._rest_key,
            "LUCKPERMS_REST_HTTP_PORT": str(rest_port), "LUCKPERMS_REST_HTTP_ADDRESS": "127.0.0.1",
        })
        # Advertised unconditionally, like the endpoint itself: the caller issues
        # its request either way, and a bridge that is absent or degraded decides
        # the result, not whether the call goes out.
        env.update({
            "OBLP_EDITOR_BRIDGE_LISTEN": "127.0.0.1", "OBLP_EDITOR_BRIDGE_PORT": str(bridge_port),
            "OBLP_EDITOR_BRIDGE_KEY": self._bridge_key, "OBLP_EDITOR_BRIDGE_TIMEOUT": "30",
        })
        # The verified RestConfig http.address key maps to this exact env name.
        # Downloads have no elapsed-time deadline; this covers only spawn + health.
        self.completed_steps += ("validate",)
        self._phase = "spawn"
        self._process = ManagedJavaProcess()
        async def launch():
            await self._process.start(standalone, self.data_dir, self.config.oblp_java_command, env,
                                      startup_timeout=self.config.oblp_standalone_startup_timeout)
            self.completed_steps += ("spawn",)
            self._phase = "health"
            await self._wait_ready(spec.version)
            self.completed_steps += ("health",)
            self._announce_endpoint()
        await asyncio.wait_for(launch(), self.config.oblp_standalone_startup_timeout)

    def _announce_endpoint(self):
        """Print where this owned instance listens, so it can be reached by hand.

        The keys are generated per process, never stored, and only accepted on the
        loopback address this instance owns, so they die with it: logging them
        exposes nothing that outlives the run or reaches off-host. The bridge line
        is omitted when no extension was installed, because that port serves
        nothing in that case.
        """
        bridge = (f"  bridge  {self._bridge_url}  OBLP_EDITOR_BRIDGE_KEY={self._bridge_key}"
                  if self.bridge_installed
                  else f"  bridge  {self._bridge_url}  (未安装编辑扩展，此端口不提供服务)")
        logger.info(
            "OBLP managed 已就绪。以下凭据仅本进程有效、仅 127.0.0.1 可用，重启后失效，无需保密存储：\n"
            f"  REST    {self._rest_url}  LUCKPERMS_REST_AUTH_KEYS={self._rest_key}\n"
            + bridge
        )

    async def _health(self, session, url, key):
        async with session.get(url + "/health", headers={"Authorization": "Bearer " + key}, allow_redirects=False) as response:
            if response.status in (404, 503):
                raise _ManagedNotReady(response.status, "/health")
            if response.status != 200:
                raise ManagedStandaloneError("Managed health authentication/status failed", fault=Fault("backend_auth" if response.status == 401 or response.status == 403 and url != self._bridge_url else "http", "health", "bridge" if url == self._bridge_url else "rest", status=response.status))
            if response.content_type != "application/json":
                raise ManagedStandaloneError("Malformed managed health response", fault=Fault("protocol", "health", "bridge" if url == self._bridge_url else "rest"))
            raw = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                raw.extend(chunk)
                if len(raw) > 65536:
                    raise ManagedStandaloneError("Managed health response exceeds limit", fault=Fault("protocol", "health", "bridge" if url == self._bridge_url else "rest"))
            try:
                value = json.loads(raw, object_pairs_hook=_json_pairs,
                                   parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            except (ValueError, UnicodeError, RecursionError):
                raise ManagedStandaloneError("Malformed managed health response", fault=Fault("protocol", "health", "bridge" if url == self._bridge_url else "rest")) from None
            if not isinstance(value, dict):
                raise ManagedStandaloneError("Malformed managed health response", fault=Fault("protocol", "health", "bridge" if url == self._bridge_url else "rest"))
            return value

    async def _wait_ready(self, version):
        # A Jar whose extension refuses to load never listens on its port, so the
        # bridge probe cannot be trusted to succeed eventually. But a healthy
        # bridge can take a while to come up on a loaded machine, so the give-up
        # decision is time-based, not attempt-based. LuckPerms itself needs ~29s
        # to enable on a cold host before any extension can listen, so the window
        # has to outlast that, not just the extension's own start-up.
        bridge_probe_window = 60.0
        bridge_probe_started = None
        # Loopback probes keep trust_env=False even though artifact downloads
        # honour an environment proxy: this target is the owned 127.0.0.1 port,
        # so a remote proxy would answer for something we never started.
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=min(2.0, self.config.oblp_request_timeout)), trust_env=False) as session:
            while True:
                if not self._process.alive:
                    raise ManagedStandaloneError("Owned Standalone exited before readiness")
                try:
                    # Official REST listens before its routes/logger are registered.
                    # Bridge health's official running barrier must pass before REST
                    # is touched; an early REST 500 is still fatal, never retried.
                    # Without an extension nothing listens on the editor port, so
                    # readiness cannot probe it. The endpoint stays wired for callers;
                    # their requests simply meet the degraded result.
                    if self.bridge_installed:
                        if bridge_probe_started is None:
                            bridge_probe_started = asyncio.get_running_loop().time()
                        bridge = await self._health(session, self._bridge_url, self._bridge_key)
                        if not self._process.alive:
                            raise ManagedStandaloneError("Owned Standalone exited during readiness")
                        # Health verification stays strict. A bridge that reports a
                        # version/profile this run did not select is malformed data,
                        # not a degraded bridge, and must stay fatal.
                        if (type(bridge.get("healthy")) is not bool or bridge.get("version") != "2"
                                or bridge.get("mode") != "trust_realtime" or bridge.get("luckPermsVersion") != version
                                or bridge.get("profile") != "lp-" + version):
                            raise ManagedStandaloneError("Bridge runtime version/profile mismatch", fault=Fault("compatibility", "health", "bridge"))
                        if bridge["healthy"] is False:
                            await asyncio.sleep(0.05)
                            continue
                        bridge_probe_started = None
                    rest = await self._health(session, self._rest_url, self._rest_key)
                    if not self._process.alive:
                        raise ManagedStandaloneError("Owned Standalone exited during readiness")
                    if type(rest.get("healthy")) is not bool or not isinstance(rest.get("details"), dict):
                        raise ManagedStandaloneError("Malformed REST health response", fault=Fault("protocol", "health", "rest"))
                except (_ManagedNotReady, aiohttp.ClientConnectionError, asyncio.TimeoutError):
                    if not self._process.alive:
                        raise ManagedStandaloneError("Owned Standalone exited during readiness")
                    await asyncio.sleep(0.05)
                    if (self.bridge_installed and bridge_probe_started is not None
                            and asyncio.get_running_loop().time() - bridge_probe_started >= bridge_probe_window):
                        # The extension never served this port within the window.
                        # Degrade the editor instead of stalling the backend on it.
                        self.bridge_installed = False
                        self.bridge_degraded = True
                        if self.bridge_fault is None:
                            self.bridge_fault = Fault("unavailable", "health", "editor-bridge")
                    continue
                if rest["healthy"] is True:
                    return
                await asyncio.sleep(0.05)

    def _release_confirmed(self, process, lease):
        if self._process is process and self._lease is lease and (process is None or process.state == "closed"):
            if lease is not None:
                lease.release()
            self._rest_url = self._bridge_url = self._rest_key = self._bridge_key = None
            return True
        return False

    async def _observe_process_closed(self, process, lease):
        await process.wait_closed()
        self._release_confirmed(process, lease)

    async def _cleanup(self, timeout=None):
        async with self._close_lock:
            process, lease = self._process, self._lease
            try:
                if process is not None:
                    await process.close(timeout=self.config.oblp_standalone_shutdown_timeout if timeout is None else timeout)
            finally:
                primary = sys.exc_info()[1]
                released = cleanup_call(lambda: self._release_confirmed(process, lease), primary=primary, source="lifecycle", resource="lease")
                if not released and process is not None:
                    if self._lease_observer is None or self._lease_observer.done():
                        self._lease_observer = _retain_cleanup(self._observe_process_closed(process, lease), resource="lease")

    async def _observe_startup_closed(self, task):
        try:
            await asyncio.shield(task)
        except BaseException as error:
            report_failure(error, "cleanup", "lifecycle", "startup")
        await self._cleanup()

    async def close(self):
        self._close_requested = True
        self._state = "closing"
        deadline = asyncio.get_running_loop().time() + self.config.oblp_standalone_shutdown_timeout
        task = self._starting_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                # asyncio.wait does not cancel a cancellation-resistant startup
                # and does not perform an unbounded cancellation handshake.
                _, pending = await asyncio.wait({task}, timeout=max(0, deadline - asyncio.get_running_loop().time()))
            except asyncio.CancelledError:
                if self._startup_observer is None or self._startup_observer.done():
                    self._startup_observer = _retain_cleanup(self._observe_startup_closed(task))
                raise
            if pending:
                if self._startup_observer is None or self._startup_observer.done():
                    self._startup_observer = _retain_cleanup(self._observe_startup_closed(task))
                raise ManagedStandaloneError("Managed startup cleanup is still pending", fault=Fault("unavailable", "close", "lifecycle"))
            if not task.cancelled():
                error = task.exception()
                if error is not None:
                    report_failure(error, "cleanup", "lifecycle", "startup")
        self._state = "closing"
        cleanup = _retain_cleanup(self._cleanup(timeout=max(0, deadline - asyncio.get_running_loop().time())))
        _, pending = await asyncio.wait({cleanup}, timeout=max(0, deadline - asyncio.get_running_loop().time()))
        if pending:
            raise ManagedStandaloneError("Managed process cleanup is still pending", fault=Fault("unavailable", "close", "lifecycle"))
        cleanup.result()
        self._state = "closed"
