"""Focused tests for the coordinator-facing FastMCP contract catalog."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from meta_ads_mcp import tool_contracts
from meta_ads_mcp.tool_contracts import build_tool_contracts


@dataclass
class FakeTool:
    name: str
    parameters: object
    annotations: object = None
    tags: object = field(default_factory=set)


CAMPAIGN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "campaign_id": {"type": "string", "pattern": r"^\d+$"},
        "limit": {"type": "integer", "minimum": 1},
    },
    "required": ["campaign_id"],
    "additionalProperties": False,
}


def test_builds_a_compiled_validator_from_live_schema() -> None:
    contract = build_tool_contracts(
        [FakeTool("get_campaign", CAMPAIGN_SCHEMA)]
    )["get_campaign"]

    assert contract.name == "get_campaign"
    assert contract.schema is CAMPAIGN_SCHEMA
    assert contract.effect == "read"
    assert contract.validator is not None
    assert contract.validator.is_valid({"campaign_id": "123", "limit": 5})
    assert not contract.validator.is_valid({"campaign_id": 123})
    assert not contract.validator.is_valid({"campaign_id": "abc"})
    assert not contract.validator.is_valid({})


def test_only_an_exact_call_compiles_a_schema(monkeypatch) -> None:
    """Compiling the whole catalog cost about a second on the first search of each session."""
    import asyncio

    from meta_ads_mcp import stdio  # noqa: F401 - registers every tool
    from meta_ads_mcp.coordinator import TOOL_SEARCH_TRANSFORM, mcp_server

    compiled: list[object] = []
    compile_schema = tool_contracts._compile_validator
    monkeypatch.setattr(tool_contracts, "_compile_validator", lambda schema: compiled.append(schema) or compile_schema(schema))
    monkeypatch.setattr(TOOL_SEARCH_TRANSFORM, "_contract_cache_key", None, raising=False)

    def first_match(query: str) -> str:
        return asyncio.run(mcp_server.call_tool("search_tools", {"query": query})).content[0].text.splitlines()[1]

    assert "`get_entity_insights`" in first_match("get entity insights; list ad sets")
    assert compiled == []
    assert "`get_creative`" in first_match("get_creative(creative_id='123')")
    assert "`get_creative`" in first_match("get_creative(creative_id='456')")
    assert len(compiled) == 1  # kept for the next exact call


@pytest.mark.parametrize(
    ("annotations", "tags", "name", "expected"),
    [
        ({"readOnlyHint": True}, {"write"}, "update_campaign", "read"),
        ({"readOnlyHint": False}, {"read"}, "get_campaign", "write"),
        ({"destructiveHint": True, "readOnlyHint": True}, set(), "get_campaign", "write"),
        (None, {"mutation"}, "get_campaign", "write"),
        (None, {"read-only"}, "update_campaign", "read"),
        (None, set(), "create_campaign", "write"),
        (None, set(), "exchange_code_for_token", "write"),
        (None, set(), "generate_system_user_token", "write"),
        (None, set(), "refresh_to_long_lived_token", "write"),
        (None, set(), "preview_ad", "read"),
        (None, set(), "setup_ab_test", "write"),
        (None, set(), "list_campaigns", "read"),
    ],
)
def test_effect_prefers_annotations_then_tags_then_name_fallback(
    annotations: object,
    tags: object,
    name: str,
    expected: str,
) -> None:
    contract = build_tool_contracts(
        [FakeTool(name, {"type": "object"}, annotations, tags)]
    )[name]

    assert contract.effect == expected


def test_skips_objects_without_a_live_name_and_parameters_schema() -> None:
    contracts = build_tool_contracts(
        [
            FakeTool("", {"type": "object"}),
            FakeTool("missing_schema", None),
            FakeTool("valid", {"type": "object"}),
        ]
    )

    assert set(contracts) == {"valid"}


def test_malformed_schema_has_no_validator_and_cannot_be_treated_as_valid() -> None:
    contract = build_tool_contracts(
        [FakeTool("broken", {"type": "definitely-not-a-json-type"})]
    )["broken"]

    assert contract.validator is None


def test_live_catalog_exposes_read_and_write_contracts_with_exact_validation() -> None:
    from meta_ads_mcp.coordinator import mcp_server

    components = mcp_server.local_provider._components.values()
    tools = [component for component in components if getattr(component, "name", None)]
    contracts = build_tool_contracts(tools)

    get_creative = contracts["get_creative"]
    create_campaign = contracts["create_campaign"]
    create_async_report = contracts["create_async_insights_report"]
    generate_token = contracts["generate_system_user_token"]
    assert get_creative.effect == "read"
    assert create_campaign.effect == "write"
    assert create_async_report.effect == "read"
    assert generate_token.effect == "write"
    assert get_creative.validator.is_valid({"creative_id": "123"})
    assert not get_creative.validator.is_valid({"creative_id": 123})
    assert not get_creative.validator.is_valid({})
    assert create_campaign.validator.is_valid(
        {"account_id": "act_123", "name": "Launch", "objective": "OUTCOME_TRAFFIC"}
    )
    assert not create_campaign.validator.is_valid(
        {"account_id": "act_123", "name": "Launch"}
    )


def test_live_catalog_classifies_every_current_mutation() -> None:
    from meta_ads_mcp.coordinator import mcp_server

    components = mcp_server.local_provider._components.values()
    tools = [component for component in components if getattr(component, "name", None)]
    contracts = build_tool_contracts(tools)

    assert {
        name for name, contract in contracts.items() if contract.effect == "write"
    } == {
        "create_ad",
        "create_ad_creative",
        "create_ad_set",
        "create_campaign",
        "create_custom_audience",
        "create_lookalike_audience",
        "delete_audience",
        "delete_ad",
        "delete_adset",
        "delete_campaign",
        "delete_creative",
        "delete_overflow_artifact",
        "exchange_code_for_token",
        "generate_system_user_token",
        "refresh_to_long_lived_token",
        "set_ad_status",
        "set_adset_status",
        "set_campaign_status",
        "setup_ab_test",
        "update_adset_bid_amount",
        "update_ad_creative",
        "update_adset_bid_strategy",
        "update_adset_budget",
        "update_campaign",
        "update_campaign_bid_strategy",
        "update_campaign_budget",
        "update_creative",
        "update_custom_audience",
        "upload_creative_asset",
        "create_ab_test",
        "create_lift_study",
        "update_ad_study",
        "cancel_ad_study",
        "create_catalog",
        "update_catalog",
        "create_catalog_product",
        "update_catalog_product",
        "delete_catalog_product",
        "create_product_set",
        "update_product_set",
        "delete_product_set",
        "create_product_feed",
        "update_product_feed",
        "delete_product_feed",
        "create_product_feed_upload",
        "create_feed_rule",
        "delete_feed_rule",
        "update_feed_rule",
        "connect_catalog_event_source",
        "disconnect_catalog_event_source",
        "update_adset",
        "update_ad",
        "add_audience_users",
        "remove_audience_users",
        "boost_instagram_post",
        "set_catalog_access",
        "duplicate_campaign",
        "duplicate_adset",
        "duplicate_ad",
        "batch_update_catalog_products",
        "create_ad_creative_from_inputs",
        "update_ad_creative_enhancements",
        "upload_ad_video",
        "delete_ad_image",
    }
