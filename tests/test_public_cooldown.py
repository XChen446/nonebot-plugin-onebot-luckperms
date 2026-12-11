"""Offline owned integration pacing tests; no JVM/network or original test replay."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone
from email.utils import format_datetime

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("public_cooldown_tests", ROOT / "scripts/public-cooldown.py")
pc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pc)


class Clock:
    def __init__(self, wall, mono):
        self.wall, self.mono = wall, mono
        self.sleeps = []

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.wall += seconds
        self.mono += seconds


def clock_scope(scope):
    state = json.loads(scope.path.read_text("ascii"))
    clock = Clock(state["last_wall"], state["last_mono"])
    return pc.PublicCooldown(scope.root, scope.token, scope.path,
                             wall=lambda: clock.wall, mono=lambda: clock.mono, sleep=clock.sleep), clock


@pytest.mark.asyncio
async def test_owned_scope_predebits_and_never_refunds(tmp_path):
    original = await pc.PublicCooldown.create(tmp_path, 2)
    scope, clock = clock_scope(original)
    await scope.reserve("snapshot_reservations")
    await scope.reserve("python_public_posts")
    with pytest.raises(pc.CooldownStop, match="PUBLIC_BUDGET_EXHAUSTED"):
        await scope.reserve("python_public_posts")
    summary = await scope.summary()
    assert summary["used"] == 2 and summary["snapshot_reservations"] == 1
    assert summary["python_public_posts"] == 1 and summary["retry_attempts"] == 0
    assert [int(delay) for delay in clock.sleeps] == [1]
    inherited = pc.PublicCooldown.from_environment(original.environment())
    assert (await inherited.summary())["used"] == 2
    assert original.path.exists() and original.lock_path.read_bytes() == b"\0"


@pytest.mark.asyncio
async def test_429_waits_only_for_next_different_request(tmp_path):
    scope, clock = clock_scope(await pc.PublicCooldown.create(tmp_path))
    await scope.reserve("python_public_posts")
    await scope.observe_429("3")
    assert (await scope.summary())["used"] == 1  # no replay, no automatic request
    await scope.reserve("snapshot_reservations")
    assert [int(delay) for delay in clock.sleeps] == [3]
    summary = await scope.summary()
    assert summary["rate_limits"] == 1 and summary["retry_attempts"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["661", "900", "9999999"])
async def test_long_retry_after_persisted_in_full_not_clipped(tmp_path, value):
    original = await pc.PublicCooldown.create(tmp_path)
    scope, clock = clock_scope(original)
    with pytest.raises(pc.CooldownStop, match="PUBLIC_WAIT_EXCEEDS_BOUND"):
        await scope.observe_429(value)
    state = json.loads(original.path.read_text("ascii"))
    assert state["not_before_wall"] == clock.wall + int(value)
    with pytest.raises(pc.CooldownStop, match="PUBLIC_WAIT_EXCEEDS_BOUND"):
        await scope.reserve("python_public_posts")
    assert not clock.sleeps and (await scope.summary())["used"] == 0


@pytest.mark.asyncio
async def test_single_header_beyond_budget_stops_even_when_accounting_claims_charged(tmp_path):
    # Deriving the stop from the charged increment alone let a 661s cooldown pass
    # whenever the accounting already looked charged: increment became 0 and the
    # remaining-deadline branch stayed quiet. The header itself decides.
    original = await pc.PublicCooldown.create(tmp_path)
    scope, clock = clock_scope(original)
    state = json.loads(original.path.read_text("ascii"))
    state["cooldown_charged_until_mono"] = clock.mono + 661
    original.path.write_text(json.dumps(state), encoding="ascii")
    with pytest.raises(pc.CooldownStop, match="PUBLIC_WAIT_EXCEEDS_BOUND"):
        await scope.observe_429("661")


@pytest.mark.asyncio
async def test_total_wait_budget_is_shared_and_not_per_request(tmp_path):
    scope, clock = clock_scope(await pc.PublicCooldown.create(tmp_path))
    await scope.observe_429("600")
    await scope.reserve("snapshot_reservations")
    # wait_seconds accumulates floats; its contract is whole seconds, so compare
    # on that scale. Round, not truncate: 599.999... is 600, but int() gives 599.
    assert round((await scope.summary())["wait_seconds"]) == 600
    with pytest.raises(pc.CooldownStop, match="PUBLIC_WAIT_EXCEEDS_BOUND"):
        await scope.observe_429("61")
    assert [int(delay) for delay in clock.sleeps] == [600]


@pytest.mark.asyncio
async def test_pacing_wait_does_not_consume_cooldown_budget(tmp_path):
    scope, clock = clock_scope(await pc.PublicCooldown.create(tmp_path))
    state = scope._read()
    state["not_before_wall"] = clock.wall + 130
    state["not_before_mono"] = clock.mono + 130
    scope._write(state)
    await scope.reserve("snapshot_reservations")
    assert (await scope.summary())["wait_seconds"] == 0
    assert int((await scope.summary())["pacing_seconds"]) == 130
    await scope.observe_429("600")
    await scope.reserve("python_public_posts")
    assert [int(delay) for delay in clock.sleeps] == [130, 600]
    assert round((await scope.summary())["wait_seconds"]) == 600


@pytest.mark.asyncio
async def test_final_429_retains_delay_without_attempting_another_wait(tmp_path):
    scope, clock = clock_scope(await pc.PublicCooldown.create(tmp_path))
    assert await scope.observe_429("900", final=True) == 900
    state = scope._read()
    assert state["cooldown_until_wall"] == clock.wall + 900
    assert state["rate_limits"] == 1 and not clock.sleeps
    with pytest.raises(pc.CooldownStop, match="PUBLIC_WAIT_EXCEEDS_BOUND"):
        await scope.reserve("python_public_posts")
    assert (await scope.summary())["used"] == 0


@pytest.mark.asyncio
async def test_retry_after_exceeding_remaining_deadline_stops(tmp_path):
    scope, clock = clock_scope(await pc.PublicCooldown.create(tmp_path))
    clock.wall += 899
    clock.mono += 899
    with pytest.raises(pc.CooldownStop, match="PUBLIC_WAIT_EXCEEDS_BOUND"):
        await scope.observe_429("2")
    assert not clock.sleeps


@pytest.mark.asyncio
@pytest.mark.parametrize("wall_delta,mono_delta", [(30, 0), (-30, 0), (0, -1), (10, 0)])
async def test_clock_jump_poison_survives_reopen(tmp_path, wall_delta, mono_delta):
    original = await pc.PublicCooldown.create(tmp_path)
    scope, clock = clock_scope(original)
    clock.wall += wall_delta
    clock.mono += mono_delta
    with pytest.raises(pc.CooldownStop, match="PUBLIC_CLOCK_JUMP"):
        await scope.reserve("python_public_posts")
    assert (await original.summary())["stop_reason"] == "PUBLIC_CLOCK_JUMP"
    reopened, _ = clock_scope(original)
    with pytest.raises(pc.CooldownStop, match="PUBLIC_CLOCK_JUMP"):
        await reopened.reserve("snapshot_reservations")


@pytest.mark.asyncio
async def test_cumulative_small_clock_jumps_fail_closed(tmp_path):
    scope, clock = clock_scope(await pc.PublicCooldown.create(tmp_path))
    clock.wall += 1.5
    await scope.reserve("snapshot_reservations")
    clock.wall += 1.5
    with pytest.raises(pc.CooldownStop, match="PUBLIC_CLOCK_JUMP"):
        await scope.reserve("snapshot_reservations")


@pytest.mark.asyncio
async def test_expired_scope_not_reset(tmp_path):
    scope, clock = clock_scope(await pc.PublicCooldown.create(tmp_path))
    clock.wall += 901
    clock.mono += 901
    with pytest.raises(pc.CooldownStop, match="PUBLIC_TOTAL_DEADLINE"):
        await scope.reserve("snapshot_reservations")
    assert (await scope.summary())["used"] == 0


@pytest.mark.parametrize("header", ["-1", "1.5", "nan", "garbage", "", "a" * 129,
                                      "Wed, 21 Oct 2015 07:28:00"])
def test_malformed_retry_after_fails_closed(header):
    with pytest.raises(pc.CooldownStop, match="PUBLIC_RETRY_AFTER_INVALID"):
        pc.retry_after(header, 1000)


def test_retry_after_http_date_seconds_and_missing():
    now = datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp()
    assert pc.retry_after(format_datetime(datetime.fromtimestamp(now + 60, timezone.utc), usegmt=True), now) == 60
    assert pc.retry_after("0", now) == pc.retry_after(None, now) == 1
    assert pc.retry_after(" 120 ", now) == 120


@pytest.mark.asyncio
async def test_invalid_header_poison_and_redacted_summary(tmp_path):
    original = await pc.PublicCooldown.create(tmp_path)
    scope, _ = clock_scope(original)
    with pytest.raises(pc.CooldownStop, match="PUBLIC_RETRY_AFTER_INVALID"):
        await scope.observe_429("https://secret.invalid/token")
    summary = await scope.summary()
    assert summary["stop_reason"] == "PUBLIC_RETRY_AFTER_INVALID"
    dumped = json.dumps(summary)
    for secret in (scope.token, str(scope.root), "secret.invalid", "OBLP_"):
        assert secret not in dumped
    with pytest.raises(pc.CooldownStop, match="PUBLIC_RETRY_AFTER_INVALID"):
        await scope.reserve("python_public_posts")


@pytest.mark.asyncio
async def test_scope_marker_state_and_all_three_variables_required(tmp_path):
    original = await pc.PublicCooldown.create(tmp_path)
    env = original.environment()
    for key in pc.SCOPE_KEYS:
        invalid = dict(env)
        invalid.pop(key)
        with pytest.raises(pc.CooldownStop):
            pc.PublicCooldown.from_environment(invalid)
    with pytest.raises(pc.CooldownStop):
        pc.PublicCooldown(original.root, "0" * 64, original.path)
    with pytest.raises(pc.CooldownStop):
        pc.PublicCooldown(original.root, original.token, original.root / "elsewhere.json")
    original.path.write_text("broken", "ascii")
    with pytest.raises(pc.CooldownStop, match="PUBLIC_STATE_INVALID"):
        await original.reserve("snapshot_reservations")
    assert original.path.read_text("ascii") == "broken"  # no silent reinitialize


@pytest.mark.asyncio
async def test_linked_scope_rejected(tmp_path):
    original = await pc.PublicCooldown.create(tmp_path)
    link = tmp_path / "linked"
    try:
        link.symlink_to(original.root, target_is_directory=True)
    except OSError:
        pytest.skip("OS does not permit local symlink creation")
    with pytest.raises(pc.CooldownStop, match="PUBLIC_SCOPE_INVALID"):
        pc.PublicCooldown(link, original.token, link / "state.json")


@pytest.mark.asyncio
async def test_attempt_definition_never_enables_post_replay(tmp_path):
    scope, _ = clock_scope(await pc.PublicCooldown.create(tmp_path))
    for kind in ("snapshot_reservations", "python_public_posts"):
        with pytest.raises(pc.CooldownStop, match="PUBLIC_WRITE_REPLAY_FORBIDDEN"):
            await scope.reserve(kind, attempt=2)
    for attempt in (0, 5):
        with pytest.raises(pc.CooldownStop, match="PUBLIC_ATTEMPTS_EXCEEDED"):
            await scope.reserve("read_attempts", attempt=attempt)
    assert (await scope.summary())["used"] == 0


@pytest.mark.asyncio
async def test_cancelled_wait_keeps_prior_charge_and_wait_budget(tmp_path):
    original = await pc.PublicCooldown.create(tmp_path)
    scope, clock = clock_scope(original)
    await scope.reserve("python_public_posts")
    async def cancelled(delay):
        raise asyncio.CancelledError
    scope.sleep = cancelled
    with pytest.raises(asyncio.CancelledError):
        await scope.reserve("snapshot_reservations")
    summary = await original.summary()
    assert summary["used"] == 1 and summary["wait_seconds"] == 0
    assert int(summary["pacing_seconds"]) == 1
    # OS lock has been released even on cancellation.
    assert original.lock_path.exists()


@pytest.mark.asyncio
async def test_two_independent_instances_serialize_no_burst(tmp_path):
    original = await pc.PublicCooldown.create(tmp_path, 2)
    one, clock = clock_scope(original)
    two = pc.PublicCooldown(original.root, original.token, original.path,
        wall=lambda: clock.wall, mono=lambda: clock.mono, sleep=clock.sleep)
    await asyncio.gather(one.reserve("python_public_posts"), two.reserve("snapshot_reservations"))
    assert (await original.summary())["used"] == 2 and [int(delay) for delay in clock.sleeps] == [1]


@pytest.mark.asyncio
async def test_concurrent_waiters_charge_shared_window_once(tmp_path):
    original = await pc.PublicCooldown.create(tmp_path, 2)
    one, clock = clock_scope(original)
    waiting, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def sleep(delay):
        calls.append(delay)
        if len(calls) == 2:
            waiting.set()
        await release.wait()
    one.sleep = sleep
    two = pc.PublicCooldown(original.root, original.token, original.path,
        wall=lambda: clock.wall, mono=lambda: clock.mono, sleep=sleep)
    await one.observe_429("400")
    tasks = [asyncio.create_task(scope.reserve(kind)) for scope, kind in
             ((one, "snapshot_reservations"), (two, "python_public_posts"))]
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        summary = await original.summary()
        # Two waiters charge the same window once, so the total is 400s up to
        # float error. Round rather than truncate: an accumulation of
        # 399.99999999999994 is 400, but int() would report 399.
        assert round(summary["wait_seconds"]) == 400 and summary["used"] == 0
        assert not any(task.done() for task in tasks)
    finally:
        for task in tasks:
            task.cancel()
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert pc.LOCK_WAIT == 120 and pc.MAX_WAIT == 660


@pytest.mark.asyncio
async def test_older_scope_retains_cooldown_and_charges(monkeypatch, tmp_path):
    scope, clock = clock_scope(await pc.PublicCooldown.create(tmp_path))
    await scope.reserve("python_public_posts")
    await scope.observe_429("30")
    state = scope._read()
    for key in ("pacing_seconds", "cooldown_until_wall", "cooldown_until_mono", "cooldown_charged_until_mono"):
        state.pop(key)
    scope._write(state)
    await scope.reserve("snapshot_reservations")
    assert int(clock.sleeps[0]) == 30 and (await scope.summary())["used"] == 2


@pytest.mark.asyncio
async def test_fresh_subprocesses_share_budget_and_lock_byte(tmp_path):
    scope = await pc.PublicCooldown.create(tmp_path, 2)
    code = '''import asyncio, importlib.util, os
from pathlib import Path
spec = importlib.util.spec_from_file_location("pc_child", os.environ["TEST_PC_SCRIPT"])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
async def run():
    scope = m.PublicCooldown.from_environment()
    try:
        await scope.reserve("python_public_posts")
        print("CHARGED")
    except m.CooldownStop as e:
        print(str(e))
asyncio.run(run())
'''
    env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR"}}
    env.update(scope.environment(), TEST_PC_SCRIPT=str(ROOT / "scripts/public-cooldown.py"), PYTHONDONTWRITEBYTECODE="1")
    processes = [subprocess.Popen([sys.executable, "-c", code], env=env, cwd=tmp_path,
                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
    results = [process.communicate(timeout=20) for process in processes]
    assert all(process.returncode == 0 for process in processes), results
    output = [out.strip() for out, err in results]
    assert output.count("CHARGED") == 2 and output.count("PUBLIC_BUDGET_EXHAUSTED") == 1
    assert (await scope.summary())["used"] == 2
    assert scope.lock_path.read_bytes() == b"\0"


@pytest.mark.asyncio
async def test_integration_wrapper_counts_post_and_snapshot_no_retry(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("required_pc_test", ROOT / "scripts/test-required-integration.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    scope = await pc.PublicCooldown.create(tmp_path)
    for key, value in scope.environment().items():
        monkeypatch.setenv(key, value)
    import aiohttp
    from types import ModuleType
    # Wrapper unit uses a fake module, not plugin bootstrap/metadata/root edits.
    fake_bridge = ModuleType("nonebot_plugin_onebot_luckperms.editor.bridge")
    class EditorBridgeClient:
        async def create_session(self, *args, **kwargs):
            raise AssertionError("must be replaced by offline fake")
    fake_bridge.EditorBridgeClient = EditorBridgeClient
    monkeypatch.setitem(sys.modules, fake_bridge.__name__, fake_bridge)
    calls = []
    class Response:
        status = 429
        headers = {"Retry-After": "1"}
        released = False
        def release(self):
            self.released = True
    response = Response()
    async def request(self, method, url, *args, **kwargs):
        calls.append(method)
        return response
    async def create(self, *args, **kwargs):
        return {"snapshot": "offline"}
    monkeypatch.setattr(aiohttp.ClientSession, "_request", request)
    monkeypatch.setattr(EditorBridgeClient, "create_session", create)
    gate.install_public_pacing()
    # Preserve monkeypatch restoration of installed wrapper too.
    wrapped_request = aiohttp.ClientSession._request
    wrapped_create = EditorBridgeClient.create_session
    dummy = type("Dummy", (), {})()
    # Charge a distinct snapshot before the public response blocks the run.
    # The rejected POST is not replayed, and no subsequent snapshot is started.
    await wrapped_create(dummy)
    from tests.official.harness import PublicServiceBlocked
    with pytest.raises(PublicServiceBlocked) as caught:
        await wrapped_request(dummy, "POST", "https://usercontent.luckperms.net/post")
    assert caught.value.http_status == 429 and response.released and calls == ["POST"]
    summary = await scope.summary()
    assert summary["used"] == 2 and summary["rate_limits"] == 1
    assert summary["python_public_posts"] == 1 and summary["snapshot_reservations"] == 1
    assert summary["retry_attempts"] == 0 and dummy._retry_connection is False


@pytest.mark.asyncio
@pytest.mark.parametrize("header,expected,exhausted", [
    (None, [90, 180, 360], False), ("120", [120, 180, 360], False),
    (None, [90, 180, 360], True)])
async def test_actual_upload_wrapper_retries_429_with_exponential_backoff(monkeypatch, tmp_path, header, expected, exhausted):
    import aiohttp
    from nonebot_plugin_onebot_luckperms.editor.bridge import EditorBridgeClient
    spec = importlib.util.spec_from_file_location("required_upload_retry", ROOT / "scripts/test-required-integration.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    original = await pc.PublicCooldown.create(tmp_path)
    scope, clock = clock_scope(original)
    monkeypatch.setattr(gate, "cooldown_helper", lambda: type("Pacing", (), {
        "PublicCooldown": type("Scope", (), {"from_environment": staticmethod(lambda: scope)}),
        "run_until": staticmethod(pc.run_until)}))
    calls, replies = [], []
    class Response:
        def __init__(self, status):
            self.status = status
            self.headers = {} if header is None else {"Retry-After": header}
            self.released = False
        def release(self): self.released = True
    payload = b"fixed compressed proposal"
    async def request(self, method, url, *args, **kwargs):
        calls.append(kwargs["data"])
        response = Response(429 if exhausted or len(calls) < 4 else 201)
        replies.append(response)
        return response
    monkeypatch.setattr(aiohttp.ClientSession, "_request", request)
    monkeypatch.setattr(EditorBridgeClient, "create_session", EditorBridgeClient.create_session)
    observed = gate.install_public_pacing()
    pending = aiohttp.ClientSession._request(type("Client", (), {})(), "POST",
        "https://usercontent.luckperms.net/post", data=payload, allow_redirects=False)
    if exhausted:
        from tests.official.harness import PublicServiceBlocked
        with pytest.raises(PublicServiceBlocked) as caught:
            await pending
        assert caught.value.http_status == 429 and all(response.released for response in replies)
    else:
        result = await pending
        assert result.status == 201 and not result.released
    assert calls == [payload] * 4 and all(response.released for response in replies[:3])
    assert [int(delay) for delay in clock.sleeps] == expected
    summary = await scope.summary()
    assert summary["used"] == 4 and summary["retry_attempts"] == 3
    assert observed["retry_attempts"] == 3 and observed["python_public_posts"] == 4


@pytest.mark.asyncio
async def test_parent_scope_not_adopted_from_untrusted_env_and_report_shared(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("required_parent_pc_test", ROOT / "scripts/test-required-integration.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    h = gate.helper()
    monkeypatch.setattr(h, "cache_home", lambda: tmp_path)
    monkeypatch.setattr(h, "bootstrap", lambda directory: None)
    monkeypatch.setattr(gate, "helper", lambda: h)
    for key in pc.SCOPE_KEYS:
        monkeypatch.setenv(key, "UNTRUSTED")
    seen = []
    async def phase(directory, kind, nodes, collect):
        scope = pc.PublicCooldown.from_environment()
        seen.append(scope.environment())
        return {"status": "PASS", "passed": nodes, "owned_cleanup": "PASS"}
    monkeypatch.setattr(gate, "phase", phase)
    before = dict(os.environ)
    previous = Path.cwd()
    try:
        result = await gate.execute("local", 0)
        assert result["status"] == "PASS" and len(seen) == 2 and seen[0] == seen[1]
        assert result["public_attempt_budget"]["used"] == 0
        retained = Path(seen[0][pc.SCOPE_KEYS[0]])
        assert retained.exists() and (retained / "state.json").exists()
        assert dict(os.environ) == before and Path.cwd() == previous
    finally:
        os.environ.clear(); os.environ.update(before); os.chdir(previous)


@pytest.mark.asyncio
async def test_run_until_timeout_cancels_drains_no_replay():
    cleaned = []
    async def dispatch():
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(True)
    with pytest.raises(asyncio.TimeoutError):
        await pc.run_until(dispatch(), .01)
    assert cleaned == [True]


@pytest.mark.asyncio
async def test_run_until_cancel_propagates_even_completed_same_tick():
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = []
    async def dispatch():
        calls.append(True)
        started.set()
        await finish.wait()
        return "must not mask cancellation"
    outer = asyncio.create_task(pc.run_until(dispatch(), 5))
    await started.wait()
    finish.set()
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert calls == [True]


@pytest.mark.asyncio
async def test_run_until_preserves_original_result_and_error():
    async def success():
        return 42
    assert await pc.run_until(success(), 5) == 42
    async def failure():
        raise ValueError("offline")
    with pytest.raises(ValueError, match="offline"):
        await pc.run_until(failure(), 5)


@pytest.mark.asyncio
async def test_abort_keeps_charges_and_stops_new_dispatch(tmp_path):
    scope, clock = clock_scope(await pc.PublicCooldown.create(tmp_path))
    await scope.reserve("python_public_posts")
    await scope.abort()
    with pytest.raises(pc.CooldownStop, match="PUBLIC_RUN_CANCELLED"):
        await scope.reserve("snapshot_reservations")
    summary = await scope.summary()
    assert summary["used"] == 1 and summary["stop_reason"] == "PUBLIC_RUN_CANCELLED"


@pytest.mark.asyncio
async def test_phase_cancellation_retains_worker_before_owner_cleanup(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("required_cancel_pc_test", ROOT / "scripts/test-required-integration.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    scope = await pc.PublicCooldown.create(tmp_path)
    for key, value in scope.environment().items():
        monkeypatch.setenv(key, value)
    started, terminal = asyncio.Event(), asyncio.Event()
    calls = []
    class Process:
        returncode = 0
        async def communicate(self):
            started.set()
            await terminal.wait()
            calls.append("terminal")
            return (gate.PREFIX + '{"status":"PASS","passed":[]}').encode(), b""
    async def spawn(*args, **kwargs):
        return Process()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    task = asyncio.create_task(gate.phase(owner_root, "managed", [], True))
    await started.wait()
    task.cancel()
    await asyncio.sleep(.02)
    assert not task.done() and owner_root.exists() and calls == []
    assert (await scope.summary())["stop_reason"] == "PUBLIC_RUN_CANCELLED"
    terminal.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ["terminal"]


@pytest.mark.asyncio
async def test_execute_does_not_convert_cancel_to_infra_or_green(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("required_execute_cancel_pc_test", ROOT / "scripts/test-required-integration.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    h = gate.helper()
    monkeypatch.setattr(h, "cache_home", lambda: tmp_path)
    monkeypatch.setattr(h, "bootstrap", lambda directory: None)
    monkeypatch.setattr(gate, "helper", lambda: h)
    scopes = []
    async def phase(*args):
        scopes.append(pc.PublicCooldown.from_environment())
        raise asyncio.CancelledError
    monkeypatch.setattr(gate, "phase", phase)
    before, previous = dict(os.environ), Path.cwd()
    try:
        with pytest.raises(asyncio.CancelledError):
            await gate.execute("local", 0)
        assert (await scopes[0].summary())["stop_reason"] == "PUBLIC_RUN_CANCELLED"
        assert Path.cwd() == previous and dict(os.environ) == before
    finally:
        os.environ.clear(); os.environ.update(before); os.chdir(previous)


@pytest.mark.asyncio
async def test_execute_abort_fault_and_observer_error_still_drains_before_root_cleanup(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("required_abort_fault_pc_test", ROOT / "scripts/test-required-integration.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    h = gate.helper()
    monkeypatch.setattr(h, "cache_home", lambda: tmp_path)
    monkeypatch.setattr(h, "bootstrap", lambda directory: None)
    monkeypatch.setattr(gate, "helper", lambda: h)
    # Use one actual cooldown module so both execute's owner and phase's
    # inherited instance exercise the injected state-write fault.
    monkeypatch.setattr(gate, "cooldown_helper", lambda: pc)
    started, terminal, abort_called = asyncio.Event(), asyncio.Event(), asyncio.Event()
    roots, calls = [], []
    async def abort_fault(self):
        calls.append("abort_fault")
        abort_called.set()
        raise OSError("offline injected state-write failure")
    monkeypatch.setattr(pc.PublicCooldown, "abort", abort_fault)
    class Process:
        returncode = 1
        async def communicate(self):
            started.set()
            await terminal.wait()
            calls.append("terminal")
            raise ValueError("offline observer terminal error")
    async def spawn(*args, **kwargs):
        roots.append(Path(kwargs["cwd"]).parent)
        return Process()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    before, previous = dict(os.environ), Path.cwd()
    task = asyncio.create_task(gate.execute("local", 0, collect=True))
    try:
        await started.wait()
        task.cancel()
        await abort_called.wait()
        await asyncio.sleep(0)
        assert not task.done() and roots[0].exists()
        assert calls == ["abort_fault"]  # child not terminal, no root cleanup
        terminal.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == ["abort_fault", "terminal", "abort_fault"]
        assert not roots[0].exists()
        assert Path.cwd() == previous and dict(os.environ) == before
    finally:
        terminal.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        os.environ.clear(); os.environ.update(before); os.chdir(previous)
