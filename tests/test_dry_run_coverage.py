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
