"""Owned integration-only shared pacing; no network, retry loop or app config.

Every reservation is charged BEFORE dispatch and never refunded (including
cancellation/unknown outcome). Snapshot reservations bound possible JVM uploads,
not measured JVM HTTP calls. Four attempts means initial + at most three retries
for a separately proven read-only caller; this module never replays a request.
Create/apply/trust are never replayed. Exact bytebin uploads rejected with 429
may retry with explicit rejected-upload accounting.
State/lock/marker survive worker cleanup; only the explicit owner may remove them
once no child is alive. Same-user concurrent path replacement is out of scope.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
import errno
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time

SCOPE_KEYS = ("OBLP_PUBLIC_RUN_ROOT", "OBLP_PUBLIC_RUN_TOKEN", "OBLP_PUBLIC_RUN_STATE")
MAX_BUDGET = 48
MAX_WAIT = 660.0
LOCK_WAIT = 120.0
TOTAL_DEADLINE = 900.0
MAX_ATTEMPTS = 4  # includes initial dispatch; POST has exactly one permitted dispatch
CLOCK_TOLERANCE = 2.0


class CooldownStop(RuntimeError):
    """Static safe reason only, never URL/body/environment/credential evidence."""


def _safe_directory(path):
    path = Path(path).absolute()  # resolve would hide links/reparse ancestors
    for part in reversed((path, *path.parents)):
        info = part.lstat()
        if (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise CooldownStop("PUBLIC_SCOPE_INVALID")
    return path


def _regular(path, flags=os.O_RDONLY):
    _safe_directory(path.parent)
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
            or getattr(before, "st_file_attributes", 0) & 0x400):
        raise CooldownStop("PUBLIC_SCOPE_INVALID")
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened, after = os.fstat(fd), path.lstat()
        if ((opened.st_dev, opened.st_ino) != (after.st_dev, after.st_ino)
                or not stat.S_ISREG(opened.st_mode) or getattr(after, "st_file_attributes", 0) & 0x400):
            raise CooldownStop("PUBLIC_SCOPE_INVALID")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def retry_after(value, wall):
    """Return full server delay, never clip. Missing header uses 1s fallback.

    Accept nonnegative integer delta-seconds or timezone-aware HTTP date.
    Invalid headers fail closed; past dates still receive the minimum 1s pacing.
    """
    if value is None:
        return 1.0
    if not isinstance(value, str) or not value or len(value) > 128:
        raise CooldownStop("PUBLIC_RETRY_AFTER_INVALID")
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value, re.ASCII):
        delay = float(value)
    else:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                raise ValueError
            delay = date.astimezone(timezone.utc).timestamp() - wall
        except (ValueError, TypeError, OverflowError):
            raise CooldownStop("PUBLIC_RETRY_AFTER_INVALID") from None
    if not math.isfinite(delay):
        raise CooldownStop("PUBLIC_RETRY_AFTER_INVALID")
    return max(1.0, delay)


async def run_until(pending, remaining):
    """Bound a dispatch without wait_for's cancellation/result same-tick race.

    Existing client timeout remains authoritative when shorter. No retry is
    performed; cancellation cancels and drains the owned task, then propagates.
    """
    task = asyncio.ensure_future(pending)
    try:
        done, _ = await asyncio.wait({task}, timeout=remaining)
        if task not in done:
            raise asyncio.TimeoutError
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        # Retain the task until its owned cleanup completes, never orphan it.
        await asyncio.gather(task, return_exceptions=True)


class PublicCooldown:
    def __init__(self, root, token, state, *, wall=time.time, mono=time.monotonic,
                 sleep=asyncio.sleep):
        self.root = _safe_directory(root)
        self.token = token
        self.path = Path(state).absolute()
        if (self.path != self.root / "state.json" or not isinstance(token, str)
                or not re.fullmatch(r"[0-9a-f]{64}", token)):
            raise CooldownStop("PUBLIC_SCOPE_INVALID")
        self.wall, self.mono, self.sleep = wall, mono, sleep
        self._validate_owner()
        self.lock_path = self.root / "state.lock"
        self._local_lock = asyncio.Lock()

    def _validate_owner(self):
        with _regular(self.root / ".public-run-owner") as marker:
            value = marker.read(65)
        if not hmac.compare_digest(value, self.token.encode("ascii")):
            raise CooldownStop("PUBLIC_SCOPE_INVALID")

    @classmethod
    async def create(cls, home, budget=MAX_BUDGET):
        if type(budget) is not int or not 0 <= budget <= MAX_BUDGET:
            raise ValueError("Public budget must be between 0 and 48")
        _safe_directory(home)
        root = Path(tempfile.mkdtemp(prefix="public-run-", dir=home)).absolute()
        token = secrets.token_hex(32)
        fd = os.open(root / ".public-run-owner", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as marker:
            marker.write(token.encode("ascii"))
            marker.flush()
            os.fsync(marker.fileno())
        instance = cls(root, token, root / "state.json")
        async with instance._locked():
            now, mono = instance.wall(), instance.mono()
            instance._write({"version": 1, "owner_hash": hashlib.sha256(token.encode()).hexdigest(),
                "budget": budget, "used": 0, "snapshot_reservations": 0,
                "python_public_posts": 0, "rate_limits": 0, "retry_attempts": 0,
                "wait_events": 0, "wait_seconds": 0.0, "pacing_seconds": 0.0,
                "cooldown_until_wall": now, "cooldown_until_mono": mono,
                "cooldown_charged_until_mono": mono,
                "created_wall": now, "deadline_wall": now + TOTAL_DEADLINE,
                "created_mono": mono, "deadline_mono": mono + TOTAL_DEADLINE,
                "last_wall": now, "last_mono": mono,
                "not_before_wall": now, "not_before_mono": mono, "stop_reason": None,
                "last_stop_reason": None})
        return instance

    @classmethod
    def from_environment(cls, env=None):
        env = os.environ if env is None else env
        try:
            return cls(*(env[key] for key in SCOPE_KEYS))
        except (KeyError, OSError, ValueError):
            raise CooldownStop("PUBLIC_SCOPE_INVALID") from None

    def environment(self):
        return dict(zip(SCOPE_KEYS, (str(self.root), self.token, str(self.path))))

    @asynccontextmanager
    async def _locked(self):
        # OS locks across processes and a local async lock across tasks. Lock byte
        # initialization happens only AFTER OS ownership (Windows EOF race).
        async with self._local_lock:
            self._validate_owner()
            _safe_directory(self.root)
            try:
                info = self.lock_path.lstat()
            except FileNotFoundError:
                info = None
            if info is not None and (not stat.S_ISREG(info.st_mode)
                    or stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400):
                raise CooldownStop("PUBLIC_SCOPE_INVALID")
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.lock_path, flags, 0o600)
            file = os.fdopen(fd, "r+b", buffering=0)
            started = self.mono()
            locked = False
            try:
                after = self.lock_path.lstat()
                opened = os.fstat(fd)
                if ((opened.st_dev, opened.st_ino) != (after.st_dev, after.st_ino)
                        or not stat.S_ISREG(opened.st_mode) or getattr(after, "st_file_attributes", 0) & 0x400):
                    raise CooldownStop("PUBLIC_SCOPE_INVALID")
                while True:
                    try:
                        if os.name == "nt":
                            import msvcrt
                            file.seek(0)
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError as error:
                        if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                            raise
                        if self.mono() - started >= LOCK_WAIT:
                            raise CooldownStop("PUBLIC_LOCK_WAIT_EXCEEDED") from None
                        await self.sleep(0.05)
                if os.fstat(fd).st_size == 0:
                    file.seek(0)
                    file.write(b"\0")
                yield
            finally:
                try:
                    if locked:
                        if os.name == "nt":
                            import msvcrt
                            file.seek(0)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    file.close()  # never unlink the lock inode

    def _read(self):
        try:
            with _regular(self.path) as file:
                raw = file.read(8193)
            if len(raw) > 8192:
                raise ValueError
            state = json.loads(raw)
            if (state["version"] != 1 or state["owner_hash"] != hashlib.sha256(self.token.encode()).hexdigest()
                    or type(state["budget"]) is not int or not 0 <= state["budget"] <= MAX_BUDGET
                    or type(state["used"]) is not int or not 0 <= state["used"] <= state["budget"]):
                raise ValueError
            state.setdefault("pacing_seconds", 0.0)
            state.setdefault("cooldown_until_wall", state["not_before_wall"])
            state.setdefault("cooldown_until_mono", state["not_before_mono"])
            state.setdefault("cooldown_charged_until_mono", state["last_mono"])
            for field in ("created_wall", "deadline_wall", "created_mono", "deadline_mono",
                          "last_wall", "last_mono", "not_before_wall", "not_before_mono",
                          "cooldown_until_wall", "cooldown_until_mono", "cooldown_charged_until_mono"):
                if type(state[field]) not in (int, float) or not math.isfinite(state[field]):
                    raise ValueError
            if (abs(state["deadline_wall"] - state["created_wall"] - TOTAL_DEADLINE) > .001
                    or abs(state["deadline_mono"] - state["created_mono"] - TOTAL_DEADLINE) > .001):
                raise ValueError
            for field in ("snapshot_reservations", "python_public_posts", "rate_limits", "retry_attempts", "wait_events"):
                if type(state[field]) is not int or state[field] < 0:
                    raise ValueError
            if (type(state.get("pacing_seconds")) not in (int, float)
                    or not math.isfinite(state["pacing_seconds"]) or state["pacing_seconds"] < 0):
                raise ValueError
            if (type(state["wait_seconds"]) not in (int, float)
                    or not math.isfinite(state["wait_seconds"]) or state["wait_seconds"] < 0 or int(state["wait_seconds"]) > int(MAX_WAIT)
                    or state["snapshot_reservations"] + state["python_public_posts"] + state.get("read_attempts", 0) != state["used"]
                    or state["stop_reason"] not in (None, "PUBLIC_CLOCK_JUMP", "PUBLIC_RETRY_AFTER_INVALID", "PUBLIC_RUN_CANCELLED")):
                raise ValueError
            if state.get("last_stop_reason") not in (None, "PUBLIC_CLOCK_JUMP", "PUBLIC_RETRY_AFTER_INVALID",
                    "PUBLIC_TOTAL_DEADLINE", "PUBLIC_BUDGET_EXHAUSTED", "PUBLIC_WAIT_EXCEEDS_BOUND", "PUBLIC_RUN_CANCELLED"):
                raise ValueError
            if type(state.get("read_attempts", 0)) is not int or not 0 <= state.get("read_attempts", 0) <= state["used"]:
                raise ValueError
            return state
        except (OSError, ValueError, KeyError, TypeError):
            raise CooldownStop("PUBLIC_STATE_INVALID") from None

    def _write(self, state):
        fd, name = tempfile.mkstemp(prefix=".state-", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as file:
                json.dump(state, file, allow_nan=False, separators=(",", ":"))
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, self.path)
            if os.name != "nt":
                fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            Path(name).unlink(missing_ok=True)

    def _clock(self, state):
        now, mono = self.wall(), self.mono()
        if (not math.isfinite(now) or not math.isfinite(mono) or mono < state["last_mono"]
                or now < state["last_wall"] - CLOCK_TOLERANCE
                or abs((now - state["last_wall"]) - (mono - state["last_mono"])) > CLOCK_TOLERANCE
                or abs((now - state["created_wall"]) - (mono - state["created_mono"])) > CLOCK_TOLERANCE):
            state["stop_reason"] = "PUBLIC_CLOCK_JUMP"
            state["last_stop_reason"] = "PUBLIC_CLOCK_JUMP"
            self._write(state)
            raise CooldownStop("PUBLIC_CLOCK_JUMP")
        state.update(last_wall=now, last_mono=mono)
        return now, mono

    async def reserve(self, kind, *, attempt=1, rejected_upload=False):
        """Charge one impending dispatch; return remaining request deadline.

        No arbitrary request labels/keys are persisted. Explicit attempt >1 is
        for read-only dispatch accounting, not permission to replay a POST.
        """
        if kind not in {"snapshot_reservations", "python_public_posts", "read_attempts"}:
            raise ValueError("Invalid public attempt kind")
        if type(attempt) is not int or not 1 <= attempt <= MAX_ATTEMPTS:
            raise CooldownStop("PUBLIC_ATTEMPTS_EXCEEDED")
        if type(rejected_upload) is not bool or rejected_upload and kind != "python_public_posts":
            raise ValueError("Invalid rejected-upload accounting")
        if kind != "read_attempts" and attempt != 1 and not rejected_upload:
            raise CooldownStop("PUBLIC_WRITE_REPLAY_FORBIDDEN")
        while True:
            async with self._locked():
                state = self._read()
                now, mono = self._clock(state)
                remaining = min(state["deadline_wall"] - now, state["deadline_mono"] - mono)
                delay = max(0.0, state["not_before_wall"] - now, state["not_before_mono"] - mono)
                cooldown_delay = max(0.0, state.get("cooldown_until_wall", now) - now,
                                     state.get("cooldown_until_mono", mono) - mono)
                uncharged_cooldown = max(0.0, mono + cooldown_delay - max(mono, state["cooldown_charged_until_mono"]))
                reason = state["stop_reason"]
                if remaining <= 0:
                    reason = "PUBLIC_TOTAL_DEADLINE"
                elif state["used"] >= state["budget"]:
                    reason = "PUBLIC_BUDGET_EXHAUSTED"
                elif (cooldown_delay > MAX_WAIT
                        or uncharged_cooldown + state["wait_seconds"] > MAX_WAIT
                        or delay >= remaining):
                    reason = "PUBLIC_WAIT_EXCEEDS_BOUND"
                if reason:
                    state["last_stop_reason"] = reason
                    self._write(state)
                    raise CooldownStop(reason)
                if delay <= 0:
                    state["used"] += 1
                    state[kind] = state.get(kind, 0) + 1
                    state["retry_attempts"] += int(attempt > 1)
                    state["not_before_wall"] = now + 1.0
                    state["not_before_mono"] = mono + 1.0
                    self._write(state)
                    return remaining
                state["wait_events"] += 1
                state["wait_seconds"] += uncharged_cooldown
                state["cooldown_charged_until_mono"] = max(state["cooldown_charged_until_mono"], mono + cooldown_delay)
                state["pacing_seconds"] = state.get("pacing_seconds", 0.0) + max(0.0, delay - cooldown_delay)
                self._write(state)
            await self.sleep(delay)  # cancelled wait leaves all prior charges intact

    async def observe_429(self, header=None, *, minimum=0.0, final=False):
        """Every observed 429 updates shared cooldown, regardless of method.

        Unknown write outcomes are never retried. A long valid header is stored
        in full before stopping, so later authorized work cannot erase cooldown.
        """
        if type(minimum) not in (int, float) or not math.isfinite(minimum) or minimum < 0 or type(final) is not bool:
            raise ValueError("Invalid backoff delay")
        async with self._locked():
            state = self._read()
            now, mono = self._clock(state)
            state["rate_limits"] += 1
            try:
                delay = max(minimum, retry_after(header, now))
            except CooldownStop:
                state["stop_reason"] = "PUBLIC_RETRY_AFTER_INVALID"
                state["last_stop_reason"] = "PUBLIC_RETRY_AFTER_INVALID"
                self._write(state)
                raise
            state["not_before_wall"] = max(state["not_before_wall"], now + delay)
            state["not_before_mono"] = max(state["not_before_mono"], mono + delay)
            state["cooldown_until_wall"] = max(state.get("cooldown_until_wall", now), now + delay)
            state["cooldown_until_mono"] = max(state.get("cooldown_until_mono", mono), mono + delay)
            cooldown_delay = max(0.0, state["cooldown_until_wall"] - now, state["cooldown_until_mono"] - mono)
            increment = max(0.0, mono + cooldown_delay - max(mono, state["cooldown_charged_until_mono"]))
            # A single header longer than the whole wait budget stops on its own
            # facts. Deriving the stop from charged accounting alone let a 661s
            # cooldown through whenever the increment looked already charged.
            # Compare the real accumulated value: truncating 660.999 to 660 let a
            # cooldown through that had actually exceeded the budget.
            exceeded = (delay > MAX_WAIT
                        or increment + state["wait_seconds"] > MAX_WAIT
                        or cooldown_delay >= min(state["deadline_wall"] - now, state["deadline_mono"] - mono))
            if exceeded and not final:
                state["last_stop_reason"] = "PUBLIC_WAIT_EXCEEDS_BOUND"
            self._write(state)
            if exceeded and not final:
                raise CooldownStop("PUBLIC_WAIT_EXCEEDS_BOUND")
            return delay

    async def abort(self):
        """Stop admission without refunding attempts or killing active writes."""
        async with self._locked():
            state = self._read()
            state["stop_reason"] = "PUBLIC_RUN_CANCELLED"
            state["last_stop_reason"] = "PUBLIC_RUN_CANCELLED"
            self._write(state)

    async def summary(self):
        async with self._locked():
            state = self._read()
            # Read-only summary works even when deadline/clock is poisoned.
            fields = ("budget", "used", "snapshot_reservations", "python_public_posts",
                      "rate_limits", "retry_attempts", "wait_events", "wait_seconds", "stop_reason")
            return {**{key: state[key] for key in fields}, "pacing_seconds": state.get("pacing_seconds", 0.0),
                    "readonly_accounting_max_attempts_including_initial": MAX_ATTEMPTS,
                    "http_retry_implemented": True,
                     "retry_scope": "exact_bytebin_upload_429_only",
                    "last_stop_reason": state.get("last_stop_reason"),
                    "write_attempts_per_request": 1, "rejected_upload_max_attempts": MAX_ATTEMPTS,
                     "max_wait_seconds": MAX_WAIT,
                    "total_deadline_seconds": TOTAL_DEADLINE, "state_retained": True}
