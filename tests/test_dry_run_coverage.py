"""Every tool that changes something can be rehearsed, and a new one cannot be added without it.

A write tool is one the read-only gate blocks. Each must take `dry_run` or
`validate_only`, except the token tools named below. A tool that takes `dry_run`
must either go through the shared guard (`meta_ads_mcp.rehearsal.rehearsable`,
which stops change requests in `GraphAPIClient.request`) or be one of the older
tools named below that return their own rehearsal before sending anything.
"""

from __future__ import annotations

from dry_run_support import no_http  # noqa: F401  (first import: blocks outgoing HTTP, then imports the server)

import pytest

from meta_ads_mcp.coordinator import mcp_server
from meta_ads_mcp.read_only import read_only_tool_names

pytestmark = pytest.mark.usefixtures("no_http")

# These change no ad object: they exchange or issue access tokens. A rehearsal would
# have nothing to show but the request for a token.
NO_REHEARSAL = {
    "exchange_code_for_token",
    "generate_system_user_token",
    "refresh_to_long_lived_token",
}

# Tools that had dry_run before the shared guard existed. Each returns its own
# rehearsal response before it sends anything and is tested in its own test file.
OWN_DRY_RUN = {
    "batch_update_catalog_products",
    "create_ab_test",
    "create_ad_creative_from_inputs",
    "create_product_feed_upload",
    "delete_ad_image",
    "duplicate_ad",
    "duplicate_adset",
    "duplicate_campaign",
    "set_catalog_access",
    "update_ad_creative_enhancements",
    "update_feed_rule",
    "upload_ad_video",
}

# Tools whose rehearsal is a request Meta checks without applying.
VALIDATE_ONLY = {
    "boost_instagram_post",
    "create_ad",
    "create_ad_set",
    "create_campaign",
    "update_ad",
    "update_adset",
}


def _tools() -> dict[str, object]:
    return {
        tool.name: tool
        for tool in mcp_server.local_provider._components.values()
        if hasattr(tool, "parameters")
    }


def _write_tools() -> dict[str, object]:
    allowed = set(read_only_tool_names())
    return {name: tool for name, tool in _tools().items() if name not in allowed}


def _properties(tool: object) -> dict[str, object]:
    return (tool.parameters or {}).get("properties", {})


def _goes_through_the_guard(tool: object) -> bool:
    function = tool.fn
    while function is not None:
        if getattr(function, "__rehearsable__", False):
            return True
        function = getattr(function, "__wrapped__", None)
    return False


def test_every_write_tool_can_be_rehearsed() -> None:
    missing = sorted(
        name
        for name, tool in _write_tools().items()
        if name not in NO_REHEARSAL and not {"dry_run", "validate_only"} & set(_properties(tool))
    )
    assert missing == [], f"write tools with neither dry_run nor validate_only: {missing}"


def test_the_named_exceptions_are_real_and_still_exceptions() -> None:
    writes = _write_tools()
    assert NO_REHEARSAL <= set(writes)
    for name in NO_REHEARSAL:
        assert not {"dry_run", "validate_only"} & set(_properties(writes[name])), name


def test_every_dry_run_goes_through_the_guard_or_is_a_named_older_tool() -> None:
    tools = _tools()
    with_dry_run = {name for name, tool in tools.items() if "dry_run" in _properties(tool)}
    guarded = {name for name in with_dry_run if _goes_through_the_guard(tools[name])}
    assert with_dry_run - guarded == OWN_DRY_RUN
    assert not guarded & OWN_DRY_RUN


def test_validate_only_tools_are_the_named_six() -> None:
    tools = _tools()
    assert {name for name, tool in tools.items() if "validate_only" in _properties(tool)} == VALIDATE_ONLY


def test_dry_run_is_an_optional_boolean_defaulting_to_false_everywhere() -> None:
    for name, tool in _tools().items():
        properties = _properties(tool)
        if "dry_run" not in properties:
            continue
        assert properties["dry_run"].get("type") == "boolean", name
        assert properties["dry_run"].get("default") is False, name
        assert "dry_run" not in (tool.parameters or {}).get("required", []), name


def test_the_counts_today() -> None:
    writes = _write_tools()
    tools = _tools()
    guarded = [name for name in tools if _goes_through_the_guard(tools[name])]
    assert len(writes) == 63
    assert len(guarded) == 42
    assert set(guarded) <= set(writes)
    assert len(guarded) + len(OWN_DRY_RUN) + len(VALIDATE_ONLY) + len(NO_REHEARSAL) == 63


def test_every_guarded_tool_says_so_in_its_description() -> None:
    tools = _tools()
    for name, tool in tools.items():
        if _goes_through_the_guard(tool):
            assert "dry_run " in (tool.description or ""), name


def test_feed_rule_delete_rehearsal_warns_that_meta_may_refuse_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rehearsal cannot find out that Meta has retired this delete, so it passes on what is known."""
    from dry_run_support import assert_rehearsal_is_truthful
    from meta_ads_mcp.tools import catalog_feeds

    rule = {"id": "123", "attribute": "brand", "rule_type": "mapping_rule", "params": {"map_from": "maker"}}
    check = assert_rehearsal_is_truthful(
        monkeypatch,
        catalog_feeds.delete_feed_rule,
        {"rule_id": "123"},
        {"GET 123": rule, "DELETE 123": {"success": True}},
    )
    assert check.rehearsal["warning"] == catalog_feeds.RULE_DELETE_MAY_BE_REFUSED
    assert "retired" in check.rehearsal["warning"]
    assert "warning" not in check.real_result


def test_the_change_tool_guidance_names_both_rehearsal_options() -> None:
    from dry_run_support import run_tool
    from meta_ads_mcp.tools import utility

    notes = " ".join(run_tool(utility.list_mutation_tools, {})["safety_notes"])
    assert "dry_run=true" in notes and "validate_only=true" in notes
    for name in VALIDATE_ONLY:
        assert name in notes
    assert "happens in one call" in notes


# ---- Each guarded tool is exercised, and no tool has another way to send a request. ----


def _cases() -> dict[str, tuple]:
    """One valid call per guarded tool, taken from the four per-area test files."""
    import importlib

    found: dict[str, tuple] = {}
    for area in ("execution", "campaigns_creatives", "audiences_experiments", "catalogs"):
        module = importlib.import_module(f"test_dry_run_{area}")
        for case in module.CASES:
            found.setdefault(case[0].__name__, (case[0], case[1], case[2]))
        for tool in getattr(module, "UPLOAD_TOOLS", []):
            found.setdefault(tool.__name__, (tool, module.UPLOAD_CASES[0][0], module.UPLOAD_ANSWERS))
    return found


def test_every_guarded_tool_has_a_case_that_runs_it_against_the_http_layer() -> None:
    """The marker on a tool proves nothing by itself; each guarded tool must also be run.

    The per-area files run every case in CASES for real and as a rehearsal and assert, at
    the HTTP layer, that the rehearsal sent nothing but reads. This test fails when a tool
    is guarded but has no such case.
    """
    tools = _tools()
    guarded = {name for name in tools if _goes_through_the_guard(tools[name])}
    cases = _cases()
    assert set(cases) == guarded
    # The function the cases run is the one the server has registered under that name.
    for name, (function, _arguments, _answers) in cases.items():
        assert tools[name].fn is function, name


def test_only_the_graph_client_can_send_a_request() -> None:
    """A rehearsal is enforced in GraphAPIClient.request, so nothing else may send.

    No module but graph_api.py may build an HTTP client or import another way to reach
    the network, and graph_api.py hands requests to httpx in exactly one place.
    """
    import ast
    from pathlib import Path

    import meta_ads_mcp

    senders = {
        "AsyncClient", "Client", "request", "get", "post", "put", "patch", "delete", "head",
        "options", "stream", "AsyncHTTPTransport", "HTTPTransport",
    }
    other_ways = {"requests", "aiohttp", "urllib3", "socket", "websockets", "http.client", "urllib.request"}
    package = Path(meta_ads_mcp.__file__).parent
    problems: list[str] = []
    for path in sorted(package.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        where = str(path.relative_to(package))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                problems += [f"{where}: import {alias.name}" for alias in node.names if alias.name in other_ways]
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module in other_ways or any(f"{module}.{alias.name}" in other_ways for alias in node.names):
                    problems.append(f"{where}: from {module} import ...")
                if module == "httpx" and where != "graph_api.py":
                    problems += [f"{where}: from httpx import {alias.name}" for alias in node.names if alias.name in senders]
            elif (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "httpx"
                and node.attr in senders
                and where != "graph_api.py"
            ):
                problems.append(f"{where}: httpx.{node.attr}")
    assert problems == []

    graph_api = (package / "graph_api.py").read_text(encoding="utf-8")
    handed_over = [
        node
        for node in ast.walk(ast.parse(graph_api))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"request", "send", "stream", "post", "put", "patch", "delete"}
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id != "self"
    ]
    assert [(node.func.value.id, node.func.attr) for node in handed_over] == [("client", "request")]


# ---- dry_run or validate_only inside params is refused, never sent on as a field. ----


def _with_params(arguments: dict, extra: dict) -> dict:
    merged = dict(arguments)
    merged["params"] = {**(arguments.get("params") or {}), **extra}
    return merged


def _tools_with_graph_params() -> list[str]:
    tools = _tools()
    return sorted(
        name
        for name in _cases()
        if "params" in _properties(tools[name]) and name != "create_feed_rule"
    )


@pytest.mark.parametrize("name", _tools_with_graph_params())
@pytest.mark.parametrize("key", ["dry_run", "validate_only", " Dry_Run "])
@pytest.mark.parametrize("own_dry_run", [None, False, True])
def test_a_rehearsal_option_inside_params_is_refused_and_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch, name: str, key: str, own_dry_run: bool | None
) -> None:
    from dry_run_support import CannedGraph, run_tool
    from meta_ads_mcp.errors import ValidationError

    tool, arguments, answers = _cases()[name]
    called = _with_params(arguments, {key: True})
    if own_dry_run is not None:
        called["dry_run"] = own_dry_run
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(ValidationError, match="option of the tool|options of the tool"):
        run_tool(tool, called)
    assert graph.http == [], "nothing may be read or sent before the refusal"


def test_the_tools_checked_for_params_are_the_ones_expected() -> None:
    assert len(_tools_with_graph_params()) >= 10
    assert "create_custom_audience" in _tools_with_graph_params()


def test_the_shared_params_merge_refuses_a_rehearsal_option() -> None:
    from meta_ads_mcp.errors import ValidationError
    from meta_ads_mcp.graph_payload import merge_graph_payload

    for key in ("dry_run", "validate_only", "DRY_RUN"):
        with pytest.raises(ValidationError, match="option of the tool"):
            merge_graph_payload({"name": "x"}, {key: True})
    assert merge_graph_payload({"name": "x"}, {"description": "y"}) == {"name": "x", "description": "y"}


def test_a_feed_rule_may_use_dry_run_as_one_of_its_own_data_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """create_feed_rule's params is a map of the caller's own values, so the key is data there."""
    from dry_run_support import CannedGraph, run_tool

    tool, arguments, answers = _cases()["create_feed_rule"]
    graph = CannedGraph(monkeypatch, answers)
    result = run_tool(tool, {**_with_params(arguments, {"dry_run": "x"}), "dry_run": True})
    graph.assert_nothing_left()
    assert result["dry_run"] is True and "dry_run" in str(result["would_send"]["data"])


def test_the_exact_call_from_the_review_is_refused_through_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import json

    from dry_run_support import CannedGraph

    graph = CannedGraph(monkeypatch, {"POST act_123/customaudiences": {"id": "456"}})
    monkeypatch.setenv("META_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("META_READ_ONLY", "false")

    async def call() -> None:
        await mcp_server.call_tool("call_tool", {
            "tool_name": "create_custom_audience",
            "arguments": json.dumps({
                "account_id": "123", "name": "QA preview", "customer_file_source": "USER_PROVIDED_ONLY",
                "params": {"dry_run": True},
            }),
        })

    with pytest.raises(Exception, match="options of the tool"):
        asyncio.run(call())
    assert graph.http == []


# ---- An authentication field a caller put in params is not shown back. ----


@pytest.mark.parametrize("field", ["appsecret_proof", "client_secret"])
def test_a_rehearsal_hides_an_authentication_field_the_caller_supplied(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    from dry_run_support import CannedGraph, run_tool
    from meta_ads_mcp.tools import audiences

    secret = "ab" * 32
    arguments = {
        "account_id": "123", "name": "QA preview", "customer_file_source": "USER_PROVIDED_ONLY",
        "params": {field: secret, "nested": {field: secret, "list": [{field: secret}]}},
    }
    real = CannedGraph(monkeypatch, {"POST act_123/customaudiences": {"id": "456"}})
    run_tool(audiences.create_custom_audience, arguments)
    assert real.change_calls()[0].data[field] == secret, "the real request still carries it"

    rehearsed = CannedGraph(monkeypatch, {})
    result = run_tool(audiences.create_custom_audience, {**arguments, "dry_run": True})
    rehearsed.assert_nothing_left()
    assert secret not in str(result)
    assert result["would_send"]["data"][field] == "[redacted]"
    assert result["would_send"]["data"]["nested"] == {field: "[redacted]", "list": [{field: "[redacted]"}]}
    assert result["would_send"]["data"]["name"] == "QA preview"
