"""Controlled execution tools."""

from __future__ import annotations

from meta_ads_mcp.coordinator import mcp_server
from meta_ads_mcp.errors import ValidationError
from meta_ads_mcp.graph_api import get_graph_api_client
from meta_ads_mcp.money import (
    dry_run_money_units,
    from_minor_units,
    resolve_account_currency,
    to_minor_units,
    validate_positive_amount,
)
from meta_ads_mcp.normalize import refuse_read_about_other_object
from meta_ads_mcp.rehearsal import attach, rehearsable, rehearsing
from meta_ads_mcp.schemas import mutation_response
from meta_ads_mcp.tool_types import BidConstraints, CurrencyAmount


SETTABLE_STATUSES = ("ACTIVE", "PAUSED", "ARCHIVED")
_READ_NAMES = {"campaign": "campaign", "adset": "ad set", "ad": "ad"}
# Read under a rehearsal only, to show what a delete would remove: a short subset of the
# fields get_ad and get_adset request by default.
_DELETE_PREVIEW_FIELDS = {
    "ad": ["id", "name", "status", "effective_status", "adset_id"],
    "adset": ["id", "name", "status", "effective_status", "campaign_id"],
}


def _validate_status(status: str) -> str:
    """Validate mutable status input."""
    if status not in SETTABLE_STATUSES:
        raise ValidationError(
            "status must be ACTIVE, PAUSED or ARCHIVED; delete with the matching delete tool."
        )
    return status


def _validate_bid_strategy(bid_strategy: str) -> str:
    """Validate bid strategy input."""
    if not bid_strategy or not bid_strategy.strip():
        raise ValidationError("bid_strategy is required.")
    return bid_strategy.strip()


async def _set_status(object_id: str, object_type: str, status: str) -> dict[str, object]:
    """Update a status field."""
    _validate_status(status)
    client = get_graph_api_client()
    fields = ["id", "status", "effective_status"]
    previous = await client.get_object(object_id, fields=fields)
    attach(previous=previous)
    await client.update_object(object_id, data={"status": status})
    return mutation_response(
        action=f"set_{object_type}_status",
        target={f"{object_type}_id": object_id},
        previous={"status": previous.get("status") or previous.get("effective_status")},
        current={"status": status},
    )


@mcp_server.tool()
@rehearsable
async def set_campaign_status(campaign_id: str, status: str, dry_run: bool = False) -> dict[str, object]:
    """Use this for a simple campaign pause or resume without changing any other campaign fields. status is ACTIVE, PAUSED or ARCHIVED. ARCHIVED stops delivery for good: an archived object cannot be restored to active from this server, so archive only on an explicit request. dry_run returns what would be sent and sends nothing."""
    return await _set_status(campaign_id, "campaign", status)


@mcp_server.tool()
@rehearsable
async def set_adset_status(adset_id: str, status: str, dry_run: bool = False) -> dict[str, object]:
    """Use this for pause ad set, resume ad set, or simple ad set status changes without changing targeting or budget fields. status is ACTIVE, PAUSED or ARCHIVED. ARCHIVED stops delivery for good: an archived object cannot be restored to active from this server, so archive only on an explicit request. dry_run returns what would be sent and sends nothing."""
    return await _set_status(adset_id, "adset", status)


@mcp_server.tool()
@rehearsable
async def set_ad_status(ad_id: str, status: str, dry_run: bool = False) -> dict[str, object]:
    """Use this for a simple ad pause or resume without editing the ad creative or placement. status is ACTIVE, PAUSED or ARCHIVED. ARCHIVED stops delivery for good: an archived object cannot be restored to active from this server, so archive only on an explicit request. dry_run returns what would be sent and sends nothing."""
    return await _set_status(ad_id, "ad", status)


async def _delete_object(object_id: str, object_type: str) -> dict[str, object]:
    """Delete one object through an explicitly destructive tool."""
    client = get_graph_api_client()
    if rehearsing():
        found = await client.get_object(object_id, fields=_DELETE_PREVIEW_FIELDS[object_type])
        refuse_read_about_other_object(object_id, found, read=_READ_NAMES[object_type], needed_for="the dry run")
        attach(previous=found)
    result = await client.delete_object(object_id)
    return {
        "ok": True,
        "action": f"delete_{object_type}",
        "target": {f"{object_type}_id": object_id},
        "result": result,
    }


@mcp_server.tool()
@rehearsable
async def delete_adset(adset_id: str, dry_run: bool = False) -> dict[str, object]:
    """Use this only when the user explicitly wants to delete an ad set rather than pause it. dry_run reads the object and deletes nothing."""
    return await _delete_object(adset_id, "adset")


@mcp_server.tool()
@rehearsable
async def delete_ad(ad_id: str, dry_run: bool = False) -> dict[str, object]:
    """Use this only when the user explicitly wants to delete an ad rather than pause it. dry_run reads the object and deletes nothing."""
    return await _delete_object(ad_id, "ad")


async def _update_budget(
    object_id: str,
    object_type: str,
    *,
    daily_budget: float | None,
    lifetime_budget: float | None,
) -> dict[str, object]:
    """Update a budget field."""
    if (daily_budget is None and lifetime_budget is None) or (
        daily_budget is not None and lifetime_budget is not None
    ):
        raise ValidationError("Provide exactly one of daily_budget or lifetime_budget.")
    field_name, amount = (
        ("daily_budget", daily_budget)
        if daily_budget is not None
        else ("lifetime_budget", lifetime_budget)
    )
    validate_positive_amount(amount, field_name=field_name)

    client = get_graph_api_client()
    previous = await client.get_object(
        object_id,
        fields=["id", "account_id", "daily_budget", "lifetime_budget"],
    )
    refuse_read_about_other_object(object_id, previous, read=_READ_NAMES[object_type], needed_for="its account currency")
    currency = await resolve_account_currency(client, previous.get("account_id"))
    data: dict[str, object] = {}
    current: dict[str, object] = {}
    if daily_budget is not None:
        data["daily_budget"] = to_minor_units(
            daily_budget,
            currency,
            field_name="daily_budget",
        )
        current["daily_budget"] = daily_budget
    if lifetime_budget is not None:
        data["lifetime_budget"] = to_minor_units(
            lifetime_budget,
            currency,
            field_name="lifetime_budget",
        )
        current["lifetime_budget"] = lifetime_budget

    previous_response = {
        "daily_budget": from_minor_units(
            previous.get("daily_budget"), currency, field_name="daily_budget"
        ),
        "lifetime_budget": from_minor_units(
            previous.get("lifetime_budget"), currency, field_name="lifetime_budget"
        ),
    }
    attach(previous=previous_response, money_units=dry_run_money_units(currency))
    await client.update_object(object_id, data=data)
    return mutation_response(
        action=f"update_{object_type}_budget",
        target={f"{object_type}_id": object_id},
        previous=previous_response,
        current=current,
    )


async def _update_bid_amount(
    object_id: str,
    object_type: str,
    *,
    bid_amount: float,
) -> dict[str, object]:
    """Update a single bid amount field."""
    validate_positive_amount(bid_amount, field_name="bid_amount")

    client = get_graph_api_client()
    previous = await client.get_object(
        object_id,
        fields=["id", "account_id", "bid_amount"],
    )
    refuse_read_about_other_object(object_id, previous, read=_READ_NAMES[object_type], needed_for="its account currency")
    currency = await resolve_account_currency(client, previous.get("account_id"))
    encoded_bid_amount = to_minor_units(
        bid_amount,
        currency,
        field_name="bid_amount",
    )
    previous_response = {
        "bid_amount": from_minor_units(
            previous.get("bid_amount"), currency, field_name="bid_amount"
        ),
    }
    attach(previous=previous_response, money_units=dry_run_money_units(currency))
    await client.update_object(object_id, data={"bid_amount": encoded_bid_amount})
    return mutation_response(
        action=f"update_{object_type}_bid_amount",
        target={f"{object_type}_id": object_id},
        previous=previous_response,
        current={"bid_amount": bid_amount},
    )


async def _update_bid_strategy(
    object_id: str,
    object_type: str,
    *,
    bid_strategy: str,
    bid_amount: float | None = None,
    bid_constraints: dict[str, object] | None = None,
) -> dict[str, object]:
    """Update bid strategy and optionally a supporting bid amount."""
    validated_bid_strategy = _validate_bid_strategy(bid_strategy)
    if bid_amount is not None:
        validate_positive_amount(bid_amount, field_name="bid_amount")

    client = get_graph_api_client()
    previous = await client.get_object(
        object_id,
        fields=["id", "account_id", "bid_strategy", "bid_amount", "bid_constraints"],
    )
    # Only an amount to send depends on the read; without one it only supplies previous.
    if bid_amount is not None:
        refuse_read_about_other_object(object_id, previous, read=_READ_NAMES[object_type], needed_for="its account currency")
    has_bid_amount = bid_amount is not None or previous.get("bid_amount") is not None
    currency = (
        await resolve_account_currency(client, previous.get("account_id"))
        if has_bid_amount
        else None
    )
    payload: dict[str, object] = {"bid_strategy": validated_bid_strategy}
    current: dict[str, object] = {"bid_strategy": validated_bid_strategy}
    if bid_amount is not None:
        payload["bid_amount"] = to_minor_units(
            bid_amount,
            currency,
            field_name="bid_amount",
        )
        current["bid_amount"] = bid_amount
    if bid_constraints is not None:
        payload["bid_constraints"] = bid_constraints
        current["bid_constraints"] = bid_constraints

    previous_response = {
        "bid_strategy": previous.get("bid_strategy"),
        "bid_amount": from_minor_units(
            previous.get("bid_amount"), currency, field_name="bid_amount"
        ),
        "bid_constraints": previous.get("bid_constraints"),
    }
    attach(previous=previous_response)
    if currency is not None:
        attach(money_units=dry_run_money_units(currency))
    await client.update_object(object_id, data=payload)
    return mutation_response(
        action=f"update_{object_type}_bid_strategy",
        target={f"{object_type}_id": object_id},
        previous=previous_response,
        current=current,
    )


@mcp_server.tool()
@rehearsable
async def update_campaign_budget(
    campaign_id: str,
    daily_budget: CurrencyAmount | None = None,
    lifetime_budget: CurrencyAmount | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Use this when the user wants to change only campaign budget, not other campaign configuration. dry_run returns what would be sent and sends nothing."""
    return await _update_budget(
        campaign_id,
        "campaign",
        daily_budget=daily_budget,
        lifetime_budget=lifetime_budget,
    )


@mcp_server.tool()
@rehearsable
async def update_adset_budget(
    adset_id: str,
    daily_budget: CurrencyAmount | None = None,
    lifetime_budget: CurrencyAmount | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Use this when the user wants to change only ad set budget, not other ad set settings. dry_run returns what would be sent and sends nothing."""
    return await _update_budget(
        adset_id,
        "adset",
        daily_budget=daily_budget,
        lifetime_budget=lifetime_budget,
    )


@mcp_server.tool()
@rehearsable
async def update_adset_bid_amount(
    adset_id: str,
    bid_amount: CurrencyAmount,
    dry_run: bool = False,
) -> dict[str, object]:
    """Use this when the user wants to change only the ad set bid amount, not status, targeting, or budget. dry_run returns what would be sent and sends nothing."""
    return await _update_bid_amount(adset_id, "adset", bid_amount=bid_amount)


@mcp_server.tool()
@rehearsable
async def update_campaign_bid_strategy(
    campaign_id: str,
    bid_strategy: str,
    dry_run: bool = False,
) -> dict[str, object]:
    """Use this when the user wants to adjust the campaign-level bidding strategy. dry_run returns what would be sent and sends nothing."""
    validated_bid_strategy = _validate_bid_strategy(bid_strategy)
    client = get_graph_api_client()
    previous = await client.get_object(campaign_id, fields=["id", "bid_strategy"])
    attach(previous={"bid_strategy": previous.get("bid_strategy")})
    await client.update_object(
        campaign_id,
        data={"bid_strategy": validated_bid_strategy},
    )
    return mutation_response(
        action="update_campaign_bid_strategy",
        target={"campaign_id": campaign_id},
        previous={"bid_strategy": previous.get("bid_strategy")},
        current={"bid_strategy": validated_bid_strategy},
    )


@mcp_server.tool()
@rehearsable
async def update_adset_bid_strategy(
    adset_id: str,
    bid_strategy: str,
    bid_amount: CurrencyAmount | None = None,
    bid_constraints: BidConstraints | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Use this when the user wants to adjust ad set bidding strategy with an optional bid amount override. dry_run returns what would be sent and sends nothing."""
    return await _update_bid_strategy(
        adset_id,
        "adset",
        bid_strategy=bid_strategy,
        bid_amount=bid_amount,
        bid_constraints=bid_constraints,
    )
