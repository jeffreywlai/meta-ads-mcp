"""The rehearsal mechanism: the guard in GraphAPIClient.request and the rehearsable decorator.

Design tests 5 (the guard), 6 (errors) and 7 (through the server), the input schema of a
rehearsable tool, and how dry_run values are read. The ten execution tools are covered in
tests/test_dry_run_execution.py.
"""

from __future__ import annotations

from dry_run_support import (  # first: blocks HTTP while the server is imported
    CannedGraph,
    Reply,
    assert_no_secrets,
    network_blocked,
    no_http,  # noqa: F401 - fixture
    run_tool,
)

with network_blocked():
    import asyncio
    import json
    from pathlib import Path

    import pytest
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from fastmcp.tools import Tool

    from meta_ads_mcp import graph_api, rehearsal
    from meta_ads_mcp.config import reload_settings
    from meta_ads_mcp.coordinator import mcp_server
    from meta_ads_mcp.errors import MetaApiError, NotFoundError, ValidationError
    from meta_ads_mcp.graph_api import get_graph_api_client
    from meta_ads_mcp.rehearsal import RehearsalStop, attach, rehearsable, rehearsing
    from meta_ads_mcp.tools import execution

pytestmark = pytest.mark.usefixtures("no_http")

EXECUTION_TOOLS = [
    "delete_ad",
    "delete_adset",
    "set_ad_status",
    "set_adset_status",
    "set_campaign_status",
    "update_adset_bid_amount",
    "update_adset_bid_strategy",
    "update_adset_budget",
    "update_campaign_bid_strategy",
    "update_campaign_budget",
]
MASTER_CONTRACT = json.loads((Path(__file__).parent / "fixtures" / "master_tool_contract.json").read_text())
REGISTERED = {tool.name: tool for tool in mcp_server.local_provider._components.values() if hasattr(tool, "fn")}

OBJECT = {"id": "123", "name": "Spring", "status": "PAUSED", "effective_status": "PAUSED", "adset_id": "456"}
ANSWERS = {"GET 123": OBJECT, "POST 123": {"success": True}, "DELETE 123": {"success": True}}


@pytest.fixture(autouse=True)
def writable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("META_READ_ONLY", raising=False)
    reload_settings()


# Small tools used to exercise the mechanism on its own.


@rehearsable
async def read_then_write(object_id: str, dry_run: bool = False) -> dict:
    client = get_graph_api_client()
    current = await client.get_object(object_id, fields=["id", "status"])
    attach(previous=current)
    await client.update_object(object_id, data={"status": "ACTIVE"})
    return {"ok": True, "written": True}


@rehearsable
async def falls_back_on_exception(object_id: str, dry_run: bool = False) -> dict:
    client = get_graph_api_client()
    try:
        await client.update_object(object_id, data={"status": "ACTIVE"})
    except Exception:  # noqa: BLE001 - the point of the test
        return {"ok": False, "fell_back": True}
    return {"ok": True}


@rehearsable
async def swallows_everything(object_id: str, dry_run: bool = False) -> dict:
    client = get_graph_api_client()
    for status in ("ACTIVE", "PAUSED", "ARCHIVED"):
        try:
            await client.update_object(object_id, data={"status": status})
        except BaseException:  # noqa: BLE001 - a tool that swallows the stop
            pass
    return {"ok": True, "went_on": True}


@rehearsable
async def refuses_first(object_id: str, dry_run: bool = False) -> dict:
    raise ValidationError("object_id is not usable.")


@rehearsable
async def sends_nothing(object_id: str, dry_run: bool = False) -> dict:
    await get_graph_api_client().get_object(object_id, fields=["id"])
    attach(previous={"seen": True})
    return {"ok": True, "changed": False}


@rehearsable(later_requests="Then it renames the new object.", show=lambda request: {**request, "data": "[hidden]"})
async def create_and_rename(object_id: str, dry_run: bool = False) -> dict:
    client = get_graph_api_client()
    created = await client.create_edge_object(object_id, "things", data={"name": "x", "secret_rows": [1, 2]})
    await client.update_object(created["id"], data={"name": "y"})
    return {"ok": True}


@rehearsable
async def sends_many(object_id: str, dry_run: bool = False) -> dict:
    client = get_graph_api_client()
    for index in range(25):
        try:
            await client.update_object(object_id, data={"index": index})
        except BaseException:  # noqa: BLE001
            pass
    return {"ok": True}


@rehearsable
async def uploads_video(account_id: str, dry_run: bool = False) -> dict:
    await get_graph_api_client().post_ad_video_upload_phase(
        account_id,
        data={"upload_phase": "transfer"},
        files={"video_file_chunk": ("clip.mp4", b"0123456789", "video/mp4")},
    )
    return {"ok": True}


@rehearsable
async def outer_tool(object_id: str, dry_run: bool = False) -> dict:
    inner = await read_then_write(object_id, dry_run=False)
    return {"ok": True, "inner": inner}


# Test 5: the guard.


def test_rehearsal_stop_is_not_an_exception() -> None:
    assert issubclass(RehearsalStop, BaseException)
    assert not issubclass(RehearsalStop, Exception)


def test_stop_passes_through_except_exception(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    result = run_tool(falls_back_on_exception, {"object_id": "123", "dry_run": True})
    assert "fell_back" not in result
    assert result["would_send"] == {"method": "POST", "path": "123", "data": {"status": "ACTIVE"}}
    graph.assert_nothing_left()


def test_tool_that_swallows_the_stop_still_returns_the_rehearsal_and_every_change_is_stopped(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    result = run_tool(swallows_everything, {"object_id": "123", "dry_run": True})
    assert "went_on" not in result
    assert result["would_send"] == {"method": "POST", "path": "123", "data": {"status": "ACTIVE"}}
    assert [request["data"]["status"] for request in result["requests"]] == ["ACTIVE", "PAUSED", "ARCHIVED"]
    assert "requests_total" not in result
    graph.assert_nothing_left()
    assert len(graph.change_calls()) == 3


def test_more_than_twenty_change_requests_are_listed_up_to_twenty_with_a_total(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    result = run_tool(sends_many, {"object_id": "123", "dry_run": True})
    assert len(result["requests"]) == 20
    assert result["requests_total"] == 25
    assert result["requests"][0] == result["would_send"]
    graph.assert_nothing_left()


def test_a_rehearsal_and_a_real_call_at_the_same_time_do_not_affect_each_other(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    rehearsal_started = asyncio.Event()
    real_done = asyncio.Event()

    @rehearsable
    async def slow_write(object_id: str, status: str, dry_run: bool = False) -> dict:
        client = get_graph_api_client()
        if dry_run:
            rehearsal_started.set()
            await real_done.wait()  # the real call runs and writes while this rehearsal is on
        else:
            await rehearsal_started.wait()
            assert not rehearsing()
        await client.update_object(object_id, data={"status": status})
        if not dry_run:
            real_done.set()
        return {"ok": True, "sent_status": status}

    async def both():
        return await asyncio.gather(
            slow_write("123", "PAUSED", dry_run=True),
            slow_write("123", "ACTIVE"),
        )

    rehearsed, real = asyncio.run(both())
    assert rehearsed["would_send"] == {"method": "POST", "path": "123", "data": {"status": "PAUSED"}}
    assert real == {"ok": True, "sent_status": "ACTIVE"}
    sent = [(call.method, call.endpoint, call.data) for call in graph.http if call.method != "GET"]
    assert sent == [("POST", "123", {"status": "ACTIVE"})]


def test_state_is_cleared_after_a_call_that_raises(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    with pytest.raises(ValidationError, match="not usable"):
        run_tool(refuses_first, {"object_id": "123", "dry_run": True})
    assert not rehearsing()

    async def rehearsal_then_real():
        with pytest.raises(ValidationError):
            await refuses_first("123", dry_run=True)
        assert not rehearsing()
        return await read_then_write("123")

    assert asyncio.run(rehearsal_then_real()) == {"ok": True, "written": True}
    assert [(call.method, call.endpoint) for call in graph.http] == [("GET", "123"), ("POST", "123")]


def test_state_is_cleared_after_a_rehearsal_that_records_a_change(monkeypatch) -> None:
    CannedGraph(monkeypatch, ANSWERS)

    async def run():
        rehearsed = await read_then_write("123", dry_run=True)
        assert not rehearsing()
        return rehearsed

    assert asyncio.run(run())["dry_run"] is True


def test_get_goes_through_and_its_answer_is_attached(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    result = run_tool(read_then_write, {"object_id": "123", "dry_run": True})
    assert [(call.method, call.endpoint) for call in graph.http] == [("GET", "123")]
    assert result == {
        "ok": True,
        "action": "read_then_write",
        "dry_run": True,
        "sent": False,
        "would_send": {"method": "POST", "path": "123", "data": {"status": "ACTIVE"}},
        "previous": OBJECT,
        "message": "Nothing was changed at Meta. would_send is the first change request read_then_write would send for these arguments.",
    }


def test_a_change_to_another_host_is_stopped_and_files_show_names_and_sizes_only(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, {})
    result = run_tool(uploads_video, {"account_id": "123", "dry_run": True})
    assert result["would_send"] == {
        "method": "POST",
        "path": "act_123/advideos",
        "data": {"upload_phase": "transfer"},
        "files": {"video_file_chunk": {"file_name": "clip.mp4", "size_bytes": 10, "content_type": "video/mp4"}},
        "host": "graph-video.facebook.com",
    }
    assert "0123456789" not in json.dumps(result)
    assert graph.http == []


def test_guard_runs_after_the_local_checks(monkeypatch) -> None:
    """A request the client would refuse before sending is refused the same way in a rehearsal."""
    graph = CannedGraph(monkeypatch, ANSWERS)

    @rehearsable
    async def bad_endpoint(dry_run: bool = False) -> dict:
        await get_graph_api_client().request("POST", "123?method=delete", data={"x": 1})
        return {}

    @rehearsable
    async def method_override(dry_run: bool = False) -> dict:
        await get_graph_api_client().request("POST", "123", data={"method": "delete"})
        return {}

    for tool in (bad_endpoint, method_override):
        with pytest.raises(ValidationError):
            run_tool(tool, {"dry_run": True})
    assert graph.calls and not graph.http


def test_guard_runs_before_the_token_is_resolved(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)

    def no_token(*_args, **_kwargs):
        raise AssertionError("the token was resolved")

    monkeypatch.setattr(graph_api, "resolve_access_token", no_token)

    @rehearsable
    async def write_only(dry_run: bool = False) -> dict:
        await get_graph_api_client().update_object("123", data={"status": "PAUSED"})
        return {}

    assert run_tool(write_only, {"dry_run": True})["would_send"]["path"] == "123"
    assert graph.http == []


def test_no_token_or_appsecret_proof_in_a_rehearsal(monkeypatch) -> None:
    monkeypatch.setenv("META_APP_SECRET", "test-app-secret")
    reload_settings()
    graph = CannedGraph(monkeypatch, ANSWERS)
    result = run_tool(read_then_write, {"object_id": "123", "dry_run": True})
    # The read did carry the proof, so the setting is live in this test.
    assert "appsecret_proof" in graph.http[0].params
    assert_no_secrets(result, "test-app-secret", graph.http[0].params["appsecret_proof"])


def test_tool_that_finishes_without_a_change_returns_its_own_response_marked(monkeypatch) -> None:
    CannedGraph(monkeypatch, ANSWERS)
    result = run_tool(sends_nothing, {"object_id": "123", "dry_run": True})
    assert result == {
        "ok": True,
        "changed": False,
        "previous": {"seen": True},
        "dry_run": True,
        "sent": False,
        "would_send": None,
    }


def test_show_is_applied_and_later_requests_is_stated(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, {"POST 123/things": {"id": "789"}, "POST 789": {"success": True}})
    result = run_tool(create_and_rename, {"object_id": "123", "dry_run": True})
    assert result["would_send"] == {"method": "POST", "path": "123/things", "data": "[hidden]"}
    assert result["later_requests"] == "Then it renames the new object."
    assert "secret_rows" not in json.dumps(result)
    assert graph.http == []


def test_attach_outside_a_rehearsal_does_nothing_and_reserved_keys_are_refused(monkeypatch) -> None:
    attach(previous={"x": 1})  # no rehearsal on: nothing happens, nothing raised

    @rehearsable
    async def bad_attach(dry_run: bool = False) -> dict:
        attach(would_send={"forged": True})
        return {}

    CannedGraph(monkeypatch, {})
    with pytest.raises(ValueError, match="would_send"):
        run_tool(bad_attach, {"dry_run": True})


def test_inner_tool_runs_straight_through_under_the_outer_rehearsal(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    result = run_tool(outer_tool, {"object_id": "123", "dry_run": True})
    assert result["action"] == "outer_tool"
    assert result["would_send"] == {"method": "POST", "path": "123", "data": {"status": "ACTIVE"}}
    assert result["previous"] == OBJECT  # attached by the inner tool
    graph.assert_nothing_left()


@pytest.mark.parametrize(
    ("call", "rehearsed"),
    [
        (lambda: read_then_write("123", True), True),
        (lambda: read_then_write("123", dry_run=True), True),
        (lambda: read_then_write(object_id="123", dry_run=True), True),
        (lambda: read_then_write("123"), False),
        (lambda: read_then_write("123", False), False),
        (lambda: read_then_write("123", dry_run=False), False),
    ],
    ids=["positional", "keyword", "all-keyword", "absent", "positional-false", "keyword-false"],
)
def test_dry_run_is_read_however_it_is_passed(monkeypatch, call, rehearsed) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    result = asyncio.run(call())
    assert result.get("dry_run", False) is rehearsed
    assert bool(graph.change_calls()) and (bool([c for c in graph.http if c.method != "GET"]) is not rehearsed)


@pytest.mark.parametrize("value", ["true", "True", 1, "yes", None, 0, "false"])
def test_direct_python_call_refuses_a_dry_run_that_is_not_a_bool(monkeypatch, value) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    with pytest.raises(ValidationError, match="dry_run must be true or false"):
        run_tool(read_then_write, {"object_id": "123", "dry_run": value})
    assert graph.calls == [] and graph.http == []


def test_decorator_requires_dry_run_false_by_default() -> None:
    with pytest.raises(TypeError, match="dry_run: bool = False"):

        @rehearsable
        async def no_dry_run(object_id: str) -> dict:
            return {}

    with pytest.raises(TypeError, match="dry_run: bool = False"):

        @rehearsable
        async def wrong_default(object_id: str, dry_run: bool = True) -> dict:
            return {}


def test_direct_python_call_of_a_registered_tool_is_a_rehearsal(monkeypatch) -> None:
    """@mcp_server.tool() hands back the decorated function, so a direct call goes through rehearsable."""
    graph = CannedGraph(monkeypatch, ANSWERS)
    assert REGISTERED["delete_ad"].fn is execution.delete_ad
    result = asyncio.run(execution.delete_ad("123", dry_run=True))
    assert result["would_send"] == {"method": "DELETE", "path": "123", "data": {}}
    graph.assert_nothing_left()


# Test 6: errors.


@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "error"),
    [
        (execution.set_ad_status, {"ad_id": "123", "status": "DELETED"}, ANSWERS, ValidationError),
        (execution.update_adset_budget, {"adset_id": "123"}, ANSWERS, ValidationError),
        (execution.update_adset_bid_strategy, {"adset_id": "123", "bid_strategy": " "}, ANSWERS, ValidationError),
        (
            execution.update_adset_budget,
            {"adset_id": "123", "daily_budget": 10},
            {"GET 123": {"id": "999", "account_id": "1"}},
            MetaApiError,
        ),
        (execution.set_campaign_status, {"campaign_id": "123", "status": "PAUSED"}, {"GET 123": Reply(404, {})}, NotFoundError),
        (execution.delete_ad, {"ad_id": "123"}, {"GET 123": Reply(404, {}), "DELETE 123": Reply(404, {})}, NotFoundError),
    ],
    ids=["bad-status", "no-budget", "blank-strategy", "read-names-other-object", "object-not-found", "delete-not-found"],
)
def test_a_tool_that_raises_before_its_change_raises_the_same_error_in_a_rehearsal(
    monkeypatch, tool, arguments, answers, error
) -> None:
    CannedGraph(monkeypatch, answers)
    with pytest.raises(error) as real:
        run_tool(tool, arguments)
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(error) as rehearsed:
        run_tool(tool, {**arguments, "dry_run": True})
    assert str(rehearsed.value) == str(real.value)
    graph.assert_nothing_left()


# Test 7: through the server.

DELETE_ARGUMENTS = {"ad_id": "123", "dry_run": True}


def _through_client(name: str, arguments: dict) -> dict:
    async def run():
        async with Client(mcp_server) as client:
            result = await client.call_tool(name, arguments)
            return result.structured_content

    return asyncio.run(run())


def test_rehearsal_through_the_server_returns_the_same_response(monkeypatch) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    direct_python = asyncio.run(execution.delete_ad("123", dry_run=True))
    server_direct = asyncio.run(mcp_server.call_tool("delete_ad", DELETE_ARGUMENTS)).structured_content
    server_routed = asyncio.run(
        mcp_server.call_tool("call_tool", {"name": "delete_ad", "arguments": DELETE_ARGUMENTS})
    ).structured_content
    client_direct = _through_client("delete_ad", DELETE_ARGUMENTS)
    client_routed = _through_client("call_tool", {"name": "delete_ad", "arguments": DELETE_ARGUMENTS})
    client_routed_text = _through_client("call_tool", {"name": "delete_ad", "arguments": json.dumps(DELETE_ARGUMENTS)})
    assert direct_python["previous"] == OBJECT
    for response in (server_direct, server_routed, client_direct, client_routed, client_routed_text):
        assert response == direct_python
    graph.assert_nothing_left()


@pytest.mark.parametrize("routed", [False, True])
def test_rehearsal_is_refused_as_blocked_in_read_only_mode(monkeypatch, routed) -> None:
    monkeypatch.setenv("META_READ_ONLY", "true")
    reload_settings()
    graph = CannedGraph(monkeypatch, ANSWERS)
    name, arguments = ("call_tool", {"name": "delete_ad", "arguments": DELETE_ARGUMENTS}) if routed else (
        "delete_ad",
        DELETE_ARGUMENTS,
    )
    with pytest.raises(ToolError, match="META_READ_ONLY"):
        asyncio.run(mcp_server.call_tool(name, arguments))
    assert graph.calls == [] and graph.http == []


# How an MCP call reads dry_run: the framework's own boolean validation, no coercion here.
_REHEARSE = [True, "true", "True", "TRUE", "yes", "on", "1", "y", "t", 1, 1.0]
_REAL = [False, "false", "no", "off", "0", 0]
_REFUSED = [None, "rehearse", "dry", "", 2, [], {}]


@pytest.mark.parametrize("value", _REHEARSE + _REAL + _REFUSED, ids=repr)
def test_dry_run_values_through_an_mcp_call(monkeypatch, value) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    arguments = {"ad_id": "123", "dry_run": value}
    if any(value is item or (value == item and type(value) is type(item)) for item in _REFUSED):
        with pytest.raises(ToolError, match="dry_run"):
            asyncio.run(mcp_server.call_tool("delete_ad", arguments))
        assert graph.calls == []
        return
    result = asyncio.run(mcp_server.call_tool("delete_ad", arguments)).structured_content
    changes = [call for call in graph.http if call.method != "GET"]
    if any(value == item and type(value) is type(item) for item in _REHEARSE):
        assert result["dry_run"] is True and changes == []
    else:
        assert "dry_run" not in result and [(c.method, c.endpoint) for c in changes] == [("DELETE", "123")]


# The input schema of a rehearsable tool.


@pytest.mark.parametrize("name", EXECUTION_TOOLS)
def test_schema_shows_dry_run_as_optional_boolean_and_other_parameters_unchanged(name) -> None:
    tool = REGISTERED[name]
    properties = tool.parameters["properties"]
    assert properties["dry_run"] == {"default": False, "type": "boolean"}
    assert "dry_run" not in tool.parameters["required"]
    assert list(properties)[-1] == "dry_run"
    master = MASTER_CONTRACT[name]
    assert set(properties) - {"dry_run"} == set(master["parameters"])
    assert set(tool.parameters["required"]) == set(master["required"])
    defaults = {key: value["default"] for key, value in properties.items() if "default" in value and key != "dry_run"}
    assert defaults == master["defaults"]
    # The decorator is transparent to the framework: the schema read from the decorated
    # function is the one read from the undecorated function.
    function = getattr(execution, name)
    assert Tool.from_function(function).parameters == Tool.from_function(function.__wrapped__).parameters
    assert tool.fn is function and function.__rehearsable__ is True


def test_rehearsal_module_records_requests_only_while_on() -> None:
    """The guard does nothing when no rehearsal is on."""
    rehearsal.guard("POST", "123", params=None, data={"a": 1}, files=None, base_url=None)
