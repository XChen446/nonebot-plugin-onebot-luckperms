"""Consumer query helpers delegate to the live official backend.

The scan and identity semantics themselves are covered by test_holders; this
module only checks wiring, the missing-backend boundary, and that nothing here
answers from local state.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nonebot_plugin_onebot_luckperms import queries
from nonebot_plugin_onebot_luckperms.adapter.identity import identity_nodes, subject_for_user
from nonebot_plugin_onebot_luckperms.backend import ActionQuery, BackendError, SearchQuery
from nonebot_plugin_onebot_luckperms.core.holders import HolderReport

U1 = "c1d60c50-70b5-4722-8057-87767557e50d"
ALERT = {"key": "mc.alert", "type": "permission", "value": True, "context": []}


def live(monkeypatch, **methods):
    client = SimpleNamespace(**methods)
    monkeypatch.setattr(queries, "get_backend", lambda: client)
    return client


@pytest.mark.parametrize("name,kwargs", [
    ("search_users", {"query": SearchQuery(key="a")}),
    ("search_groups", {"query": SearchQuery(key="a")}),
    ("find_holders", {"node_key": "a"}),
    ("lookup_user", {"username": "1"}),
    ("read_subject_identity", {"subject_id": U1}),
    ("read_effective_meta", {"subject_id": U1}),
    ("read_actions", {"query": ActionQuery()}),
])
async def test_missing_backend_raises_instead_of_answering(monkeypatch, name, kwargs):
    monkeypatch.setattr(queries, "get_backend", lambda: None)
    with pytest.raises(BackendError) as error:
        await getattr(queries, name)(**kwargs)
    assert error.value.fault.category == "not_initialized"
    assert error.value.fault.source == "rest"


async def test_search_helpers_pass_the_query_through(monkeypatch):
    query = SearchQuery(meta_key="userid")
    users = AsyncMock(return_value=[{"uniqueId": U1, "results": [ALERT]}])
    groups = AsyncMock(return_value=[])
    live(monkeypatch, search_users=users, search_groups=groups)
    assert await queries.search_users(query) == [{"uniqueId": U1, "results": [ALERT]}]
    assert await queries.search_groups(query) == []
    users.assert_awaited_once_with(query)
    groups.assert_awaited_once_with(query)


async def test_lookup_passes_keywords_and_keeps_none(monkeypatch):
    lookup = AsyncMock(return_value=None)
    live(monkeypatch, lookup_user=lookup)
    assert await queries.lookup_user(unique_id=U1) is None
    lookup.assert_awaited_once_with(username=None, unique_id=U1)


async def test_read_subject_identity_reads_direct_nodes_only(monkeypatch):
    subject = subject_for_user("654321")
    get_nodes = AsyncMock(return_value=list(identity_nodes("654321")))
    live(monkeypatch, get_nodes=get_nodes)
    assert await queries.read_subject_identity(subject) == ("onebot_v11", "654321")
    get_nodes.assert_awaited_once_with("user", subject)
    # A stored pair that does not hash back to the subject is refused.
    get_nodes.return_value = list(identity_nodes("111111"))
    assert await queries.read_subject_identity(subject) is None


async def test_find_holders_scans_through_the_live_backend(monkeypatch):
    users = AsyncMock(side_effect=[[{"uniqueId": U1, "results": [ALERT]}],
                                   [{"uniqueId": U1, "results": []}]])
    groups = AsyncMock(return_value=[{"name": "ops", "results": [ALERT]}])
    live(monkeypatch, search_users=users, search_groups=groups)
    report = await queries.find_holders("mc.alert")
    assert isinstance(report, HolderReport)
    assert list(report.users) == [U1] and list(report.groups) == ["ops"]
    assert report.subjects == (U1,)
    assert [call.args[0] for call in users.await_args_list] == [
        SearchQuery(key="mc.alert"), SearchQuery(group="ops"),
    ]
    groups.assert_awaited_once_with(SearchQuery(key="mc.alert"))
