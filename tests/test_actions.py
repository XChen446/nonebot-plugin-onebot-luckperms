"""Official action log: /lp log formatting and the public query entry point."""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_onebot_luckperms import queries
from nonebot_plugin_onebot_luckperms.adapter.identity import subject_for_user
from nonebot_plugin_onebot_luckperms.backend import ActionQuery
from nonebot_plugin_onebot_luckperms.commands import admin

UUID = "c1d60c50-70b5-4722-8057-87767557e50d"
ENTRY = {"timestamp": 1658428395,
         "source": {"uniqueId": UUID, "name": "Luck"},
         "target": {"uniqueId": UUID, "name": "Notch", "type": "user"},
         "description": "permission set minecraft.command.ban true"}


async def run(monkeypatch, parts, payload=None):
    client = SimpleNamespace(query_actions=AsyncMock(
        return_value={"entries": [ENTRY], "overallSize": 1} if payload is None else payload))
    monkeypatch.setattr(admin.permission_adapter, "check_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(admin, "get_backend", lambda: client)
    matcher = SimpleNamespace(send=AsyncMock(), tracker=admin.OperationTracker())
    await admin._dispatch(None, None, matcher, parts)
    return matcher, client


async def test_log_defaults_to_the_first_page(monkeypatch):
    matcher, client = await run(monkeypatch, ["log"])
    query = client.query_actions.await_args.args[0]
    assert (query.page_size, query.page_number) == (10, 1)
    text = matcher.send.await_args.args[0]
    assert "共 1 条，第 1 页（每页 10 条）" in text
    assert "Luck -> user:Notch" in text
    assert "permission set minecraft.command.ban true" in text
    assert time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1658428395)) in text


async def test_log_page_selector(monkeypatch):
    matcher, client = await run(monkeypatch, ["log", "page", "3"])
    query = client.query_actions.await_args.args[0]
    assert (query.page_size, query.page_number) == (10, 3)
    assert "第 3 页" in matcher.send.await_args.args[0]


@pytest.mark.parametrize("parts,attr,expected", [
    (["log", "user", "654321"], "user", subject_for_user("654321")),
    (["log", "group", "ops"], "group", "ops"),
    (["log", "track", "staff"], "track", "staff"),
    (["log", "search", "ban"], "search", "ban"),
])
async def test_log_applies_one_filter(monkeypatch, parts, attr, expected):
    matcher, client = await run(monkeypatch, parts)
    query = client.query_actions.await_args.args[0]
    assert getattr(query, attr) == expected
    assert sum(1 for name in ("source", "user", "group", "track", "search")
               if getattr(query, name) is not None) == 1


async def test_log_reports_an_empty_log(monkeypatch):
    matcher, client = await run(monkeypatch, ["log"], payload={"entries": [], "overallSize": 0})
    assert "没有返回记录" in matcher.send.await_args.args[0]


@pytest.mark.parametrize("parts", [
    ["log", "page", "0"], ["log", "page", "abc"], ["log", "page"], ["log", "bogus"],
    ["log", "user"], ["log", "page", "1", "extra"],
])
async def test_log_rejects_bad_usage(monkeypatch, parts):
    with pytest.raises(admin.CommandUsageError):
        await run(monkeypatch, parts)


async def test_log_reports_a_backend_failure_as_a_fault(monkeypatch):
    client = SimpleNamespace(query_actions=AsyncMock(side_effect=RuntimeError("boom")))
    monkeypatch.setattr(admin.permission_adapter, "check_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(admin, "get_backend", lambda: client)
    matcher = SimpleNamespace(send=AsyncMock(), tracker=admin.OperationTracker())
    result = await admin._handler(None, None, matcher, SimpleNamespace(extract_plain_text=lambda: "log"))
    # A failed log read is a read fault, never an unknown write.
    assert result.outcome == "not_started" and result.fault is not None
    assert result.fault.category == "internal" and result.fault.phase == "read"
    matcher.send.assert_awaited_once()


async def test_public_queries_delegate(monkeypatch):
    client = SimpleNamespace(query_actions=AsyncMock(return_value={"entries": [], "overallSize": 0}),
                             get_meta=AsyncMock(return_value={"meta": {}}))
    monkeypatch.setattr(queries, "get_backend", lambda: client)
    query = ActionQuery(page_size=5, page_number=1)
    assert await queries.read_actions(query) == {"entries": [], "overallSize": 0}
    client.query_actions.assert_awaited_once_with(query)
    assert await queries.read_effective_meta("u", kind="group") == {"meta": {}}
    client.get_meta.assert_awaited_once_with("group", "u")
