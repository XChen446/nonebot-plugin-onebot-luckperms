"""Offline exact public POST boundary fixtures; no real network or JVM."""
import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tests.official.harness import CleanupResidualError, PublicServiceBlocked


@pytest.fixture
def runner():
    # Each fixture owns its helper; do not install runtime/global audit hooks.
    path = Path(__file__).resolve().parents[1] / "scripts/test-managed.py"
    spec = importlib.util.spec_from_file_location("public_blocked_fixture_runner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def manual(monkeypatch):
    import aiohttp

    events = []
    client, bridge = AsyncMock(), AsyncMock()

    async def session(owner, bot_id, ctx, focus, permissions, *, realtime):
        assert realtime is False
        return {"realtime": False, "sessionId": "fixture-session",
                "snapshot": {"holders": [{"type": "user", "id": focus["id"], "nodes": []}]}}

    bridge.create_session.side_effect = session
    response = type("Response", (), {})()
    response.status = 429
    response.json = AsyncMock(side_effect=AssertionError("Failure payload must not be read"))

    class Request:
        async def __aenter__(self):
            events.append("response_enter")
            return response

        async def __aexit__(self, *exc):
            events.append("response_release")

    class Wire:
        def __init__(self, *args, **kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["timeout"].total == 45

        async def __aenter__(self):
            events.append("client_enter")
            return self

        async def __aexit__(self, *exc):
            events.append("client_release")

        def post(self, url, **kwargs):
            assert url == "https://usercontent.luckperms.net/post"
            assert kwargs["allow_redirects"] is False
            events.append("public_post")
            return Request()

    monkeypatch.setattr(aiohttp, "ClientSession", Wire)
    return client, bridge, response, events


@pytest.mark.parametrize("status", [429, 502, 503, 504])
async def test_manual_editor_releases_exact_public_response_then_raises_typed_block(runner, manual, status):
    client, bridge, response, events = manual
    response.status = status
    report = {"mode": "editor", "status": "PASS"}
    with pytest.raises(PublicServiceBlocked) as caught:
        await runner.manual_editor(client, bridge, report)
    assert type(caught.value) is PublicServiceBlocked
    assert events == ["client_enter", "public_post", "response_enter", "response_release", "client_release"]
    response.json.assert_not_awaited()
    bridge.apply.assert_not_awaited()
    assert client.delete_user.await_count == 2
    assert report == {"mode": "editor", "status": "actualBlocked", "blocked_stage": "proposal_upload",
                      "error_type": "PublicServiceBlocked", "http_status": status,
                      "public_warning": caught.value.evidence}
    assert "manual_apply_readback_replay" not in report


@pytest.mark.parametrize("status", [401, 403, 404, 500, 501, 505, True, "503"])
async def test_disallowed_public_status_is_hard_failure_not_public_warning(runner, manual, status):
    client, bridge, response, events = manual
    response.status = status
    report = {"mode": "editor", "status": "PASS"}
    with pytest.raises(RuntimeError) as caught:
        await runner.manual_editor(client, bridge, report)
    assert type(caught.value) is RuntimeError
    assert "public_warning" not in report and report["status"] != "actualBlocked"
    response.json.assert_not_awaited()
    bridge.apply.assert_not_awaited()
    assert client.delete_user.await_count == 2
    assert events[-2:] == ["response_release", "client_release"]


@pytest.mark.parametrize("mode", ["lifecycle", "unknown"])
async def test_public_typed_exception_in_wrong_mode_never_grants_warning(runner, manual, mode):
    client, bridge, response, events = manual
    report = {"mode": mode, "status": "PASS"}
    with pytest.raises(PublicServiceBlocked):
        await runner.manual_editor(client, bridge, report)
    assert report["status"] == "FAIL" and "public_warning" not in report
    assert report["blocked_stage"] == "proposal_upload"
    assert client.delete_user.await_count == 2


async def test_typed_session_creation_error_records_actual_wrong_stage_and_fails(runner, manual):
    client, bridge, response, events = manual
    bridge.create_session.side_effect = PublicServiceBlocked(503)
    report = {"mode": "editor", "status": "PASS"}
    with pytest.raises(PublicServiceBlocked):
        await runner.manual_editor(client, bridge, report)
    assert report == {"mode": "editor", "status": "FAIL", "error_type": "PublicServiceBlocked",
                      "blocked_stage": "create_session_snapshot_upload"}
    assert not events and client.delete_user.await_count == 2
    bridge.apply.assert_not_awaited()


async def test_ambiguous_bridge_503_session_creation_is_not_public_warning(runner, manual):
    from nonebot_plugin_onebot_luckperms.editor.bridge import BridgeHTTPError

    client, bridge, response, events = manual
    bridge.create_session.side_effect = BridgeHTTPError(503)
    report = {"mode": "editor", "status": "PASS"}
    with pytest.raises(BridgeHTTPError):
        await runner.manual_editor(client, bridge, report)
    assert report["status"] == "actualBlocked" and report["error_type"] == "BridgeHTTPError"
    assert report["blocked_stage"] == "create_session_snapshot_upload"
    assert "public_warning" not in report and not events
    assert client.delete_user.await_count == 2


@pytest.mark.parametrize("error", [asyncio.TimeoutError(), ConnectionResetError(),
                                    RuntimeError("private ambiguous write"), AssertionError("private assertion")])
async def test_proposal_response_unknown_writes_and_assertions_cannot_warn(runner, manual, error):
    client, bridge, response, events = manual
    response.status = 200
    response.json.side_effect = error
    report = {"mode": "editor", "status": "PASS"}
    with pytest.raises(type(error)):
        await runner.manual_editor(client, bridge, report)
    assert "public_warning" not in report
    bridge.apply.assert_not_awaited()
    assert client.delete_user.await_count == 2
    assert events[-2:] == ["response_release", "client_release"]


@pytest.mark.parametrize("error", [PublicServiceBlocked(503), RuntimeError("unknown apply outcome"),
                                    AssertionError("partial apply")])
async def test_apply_errors_remain_hard_and_never_public_warning(runner, manual, error):
    client, bridge, response, events = manual
    response.status = 200
    response.json.side_effect = None
    response.json.return_value = {"key": "fixture-key"}
    bridge.apply.side_effect = error
    report = {"mode": "editor", "status": "PASS"}
    with pytest.raises(type(error)):
        await runner.manual_editor(client, bridge, report)
    assert "public_warning" not in report
    if type(error) is PublicServiceBlocked:
        assert report["status"] == "FAIL" and report["blocked_stage"] == "apply"
    assert client.delete_user.await_count == 2


async def test_cleanup_failure_masks_public_block_as_hard_error_with_every_delete_attempted(runner, manual):
    client, bridge, response, events = manual
    client.delete_user.side_effect = PermissionError("private cleanup payload")
    report = {"mode": "editor", "status": "PASS"}
    with pytest.raises(CleanupResidualError) as caught:
        await runner.manual_editor(client, bridge, report)
    assert client.delete_user.await_count == 2
    assert "private" not in str(caught.value)
    # Simulate only the outer safe report fields after the actual cleanup error.
    report.update(stage="behavior", error_type="CleanupResidualError", retained_root_cleanup_pending=0,
                  finally_all_owned_resources_closed="PASS",
                  cycles=[{"stage": "behavior", "status": "actualBlocked", "cleanup": "PASS",
                           "stages": {"behavior": "FAIL", "cleanup": "PASS"}}])
    selected = runner.sanitize_managed_result(report)
    assert selected["status"] == "FAIL" and selected["reasons"] == ["DIAGNOSTIC_INVALID"]
    assert "public_warning" not in selected
