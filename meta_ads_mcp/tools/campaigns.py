"""Campaign management tools."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Any, TypeAlias

from pydantic import BeforeValidator, Field

from meta_ads_mcp.api_compat import validate_targeting_placements
from meta_ads_mcp.coordinator import mcp_server
from meta_ads_mcp.errors import MetaAdsError, MetaApiError, ValidationError
from meta_ads_mcp.field_reference import FIELD_REFERENCE
from meta_ads_mcp.graph_api import get_graph_api_client, normalize_account_id
from meta_ads_mcp.graph_payload import OMIT, add_validate_only, merge_graph_payload
from meta_ads_mcp.money import (
    dry_run_money_units,
    from_minor_units,
    resolve_account_currency,
    to_minor_units,
    validate_positive_amount,
)
from meta_ads_mcp.normalize import (
    blank_to_none,
    graph_id_text,
    names_other_object,
    new_object_id,
    read_collection_page,
    same_object_id,
)
from meta_ads_mcp.rehearsal import attach, rehearsable, rehearsing
from meta_ads_mcp.schemas import creation_response, mutation_response
from meta_ads_mcp.tool_types import (
    BidConstraints,
    CurrencyAmount,
    GraphId,
    ScheduleTime,
    StrictCurrencyAmount,
    StringList,
    coerce_csv_string_list,
)
from meta_ads_mcp.tools.creatives import NO_SECRETS, _refuse_payload_url_logins


def _encode_budget_field(
    payload: dict[str, Any],
    field_name: str,
    value: float | None,
    *,
    currency: str | None,
) -> None:
    """Encode a budget field into minor currency units."""
    payload[field_name] = (
        OMIT
        if value is None
        else to_minor_units(value, currency, field_name=field_name)
    )


def reject_named_and_params(named: dict[str, Any], params: dict[str, Any] | None, *, money: tuple[str, ...] = ()) -> None:
    """Refuse a field given both as a named parameter and inside params, before any network call."""
    for key, value in named.items():
        if value is not None and params and key in params:
            unit_note = (
                " The named parameter takes major currency units; a params value is sent to Meta as minor units."
                if key in money
                else ""
            )
            raise ValidationError(
                f"{key} was given both as a named parameter and inside params; give it once, "
                f"preferably as the named {key} parameter.{unit_note}"
            )


def reject_money_in_params(params: dict[str, Any] | None, money: tuple[str, ...]) -> None:
    """Refuse, before any network call, a money field the tool converts by name when it is inside params.

    The named parameter takes major units and is converted; a params value would be
    sent unconverted, so Meta would read it in minor units. Only top-level keys are
    checked. List only fields the tool itself converts from major units: amounts
    that are not converted here (bid_constraints, roas_average_floor, percentages,
    budget_schedule_specs) must keep passing through params unchanged.
    """
    if not params:
        return
    for key in money:
        if key in params:
            raise ValidationError(
                f"{key} cannot be given inside params, where Meta would read it in minor units (cents in USD). "
                f"Use the named {key} parameter, which takes major units of the account currency: "
                f"{key}=50 means 50.00 in the account currency."
            )


_CAMPAIGN_MONEY_FIELDS = ("daily_budget", "lifetime_budget", "spend_cap")


def _nonempty_object_list(value: Any, field_name: str) -> list[dict[str, Any]]:
    """Check a list of JSON objects, such as frequency_control_specs."""
    if not isinstance(value, list) or any(not isinstance(item, dict) or not item for item in value):
        raise ValidationError(f"{field_name} must be a list of non-empty objects.")
    if not value:
        raise ValidationError(f"{field_name} must not be empty; omit it instead.")
    return value


def validate_adlabels(adlabels: Any) -> list[dict[str, Any]]:
    """Check Meta ad labels: objects naming an existing label by id or a label by name.

    An empty list is valid: adlabels replaces the whole set, so it removes every label.
    """
    if isinstance(adlabels, list) and not adlabels:
        return []
    labels = _nonempty_object_list(adlabels, "adlabels")
    for label in labels:
        if not any(isinstance(label.get(key), str) and label[key].strip() for key in ("id", "name")):
            raise ValidationError('adlabels entries need an "id" or a "name", for example [{"name": "Q4"}].')
    return labels


def _nonblank_text(value: str, field_name: str) -> str:
    """Check a free-text field that must not be blank."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field_name} must not be blank.")
    return value


ADLABELS_PREVIOUS_INCOMPLETE = (
    "Meta returned more labels than one page; previous lists the first page only. "
    "The update replaced the whole label set."
)
ADLABELS_PREVIOUS_UNREADABLE = "Meta returned labels in a shape this server could not read; previous shows none."


def _adlabels_rows_unreadable(count: int) -> str:
    return (
        f"{count} of the labels Meta returned {'is' if count == 1 else 'are'} not a label with an id or a name; "
        "previous lists the others only. The update replaced the whole label set."
    )


def read_adlabels(value: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Shape labels read from Meta as a list of {id, name}, with a note when the list may not be complete.

    The labels are a list, or a page (data and paging). A page whose data is missing or not a
    list shows no labels; a further page, or a row that is not a label with an id or a name, is
    counted in the note rather than dropped silently.
    """
    if value is None:
        return None, None
    rows, unreadable, page_unreadable = read_collection_page({"data": value} if isinstance(value, list) else value)
    if page_unreadable:
        return None, ADLABELS_PREVIOUS_UNREADABLE
    labels = [
        {key: str(item[key]) if key == "id" else item[key] for key in ("id", "name") if item.get(key) is not None}
        for item in rows
    ]
    unreadable += sum(1 for label in labels if not label)
    labels = [label for label in labels if label]
    notes = []
    if isinstance(value, dict) and isinstance(value.get("paging"), dict) and value["paging"].get("next"):
        notes.append(ADLABELS_PREVIOUS_INCOMPLETE)
    if unreadable:
        notes.append(_adlabels_rows_unreadable(unreadable))
    return labels, " ".join(notes) or None

# Values from Meta's ad set reference (POST /act_{id}/adsets) and
# AdAccount.create_ad_set in facebook-python-business-sdk 26.0.2, plus PHONE_CALL:
# the reference and the SDK omit it, but Meta's call ads guide
# (marketing-api/call-ads, step 2) sets destination_type PHONE_CALL on the ad set
# and the campaign reference's objective mapping table pairs it with QUALITY_CALL.
# LEAD_FORM_MESSENGER is not added: no Meta page spells it that way, and the
# LEAD_FROM_MESSENGER of the mapping table contradicts the Messenger lead ads
# guide. Both stay reachable inside params.
ADSET_DESTINATION_TYPES = (
    "WEBSITE", "APP", "MESSENGER", "APPLINKS_AUTOMATIC", "WHATSAPP", "INSTAGRAM_DIRECT", "FACEBOOK",
    "MESSAGING_MESSENGER_WHATSAPP", "MESSAGING_INSTAGRAM_DIRECT_MESSENGER",
    "MESSAGING_INSTAGRAM_DIRECT_MESSENGER_WHATSAPP", "MESSAGING_INSTAGRAM_DIRECT_WHATSAPP",
    "SHOP_AUTOMATIC", "ON_AD", "ON_POST", "ON_EVENT", "ON_VIDEO", "ON_PAGE", "INSTAGRAM_PROFILE",
    "FACEBOOK_PAGE", "INSTAGRAM_PROFILE_AND_FACEBOOK_PAGE", "INSTAGRAM_LIVE", "FACEBOOK_LIVE", "IMAGINE",
    "PHONE_CALL",
)
ADSET_OPTIMIZATION_SUB_EVENTS = (
    "NONE", "VIDEO_SOUND_ON", "TRIP_CONSIDERATION", "TRAVEL_INTENT", "TRAVEL_INTENT_NO_DESTINATION_INTENT",
    "TRAVEL_INTENT_BUCKET_01", "TRAVEL_INTENT_BUCKET_02", "TRAVEL_INTENT_BUCKET_03",
    "TRAVEL_INTENT_BUCKET_04", "TRAVEL_INTENT_BUCKET_05", "POST_INTERACTION",
)
ADSET_MULTI_OPTIMIZATION_GOAL_WEIGHTS = ("UNDEFINED", "BALANCED", "PREFER_INSTALL", "PREFER_EVENT")
ADSET_TUNE_FOR_CATEGORIES = (
    "NONE", "EMPLOYMENT", "HOUSING", "CREDIT", "ISSUES_ELECTIONS_POLITICS", "ONLINE_GAMBLING_AND_GAMING",
    "FINANCIAL_PRODUCTS_SERVICES",
)
# Meta's reference for POST /act_{id}/campaigns lists these; the SDK at 26.0.2
# does not list the field.
CAMPAIGN_OPTIMIZATION_TYPES = ("NONE", "ICO_ONLY")

# A whole number for percentages and counts (not money). Strict, so the MCP
# layer refuses true, false, decimals and text instead of reading true as 1.
WholeNumber: TypeAlias = Annotated[int, Field(strict=True)]
# Numeric ids as a JSON array or a comma-separated string, like every string-list input.
AdIdList: TypeAlias = Annotated[
    list[GraphId],
    BeforeValidator(coerce_csv_string_list, json_schema_input_type=str | list[str]),
]
_GRAPH_ID_PATTERN = re.compile(r"[0-9]+")


def check_true_or_false(value: Any, field_name: str) -> bool:
    """Check a field that must be true or false."""
    if not isinstance(value, bool):
        raise ValidationError(f"{field_name} must be true or false.")
    return value


def check_whole_number(value: Any, field_name: str, *, minimum: int, maximum: int | None = None) -> int:
    """Check a whole number within bounds; true and false are refused."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < minimum
        or (maximum is not None and value > maximum)
    ):
        bounds = f"from {minimum} to {maximum}" if maximum is not None else f"greater than {minimum - 1}"
        raise ValidationError(f"{field_name} must be a whole number {bounds}.")
    return value


def _is_graph_id(value: Any) -> bool:
    return isinstance(value, str) and _GRAPH_ID_PATTERN.fullmatch(value) is not None


def _graph_id(value: Any, field_name: str) -> str:
    """Check a numeric Meta id passed as a string, for direct callers as well as MCP ones."""
    if not _is_graph_id(value):
        raise ValidationError(f"{field_name} must be a Meta id: digits only, passed as a string.")
    return value


def _nonempty_object(value: Any, field_name: str) -> dict[str, Any]:
    """Check a JSON object that must not be empty."""
    if not isinstance(value, dict) or not value:
        raise ValidationError(f"{field_name} must be a non-empty object; omit it instead of sending {{}}.")
    return value
# Scheduled budget increases (Meta's high demand periods): the budget_schedules
# reference and the budget_schedule_specs parameter on campaign and ad set creation.
BUDGET_SCHEDULE_VALUE_TYPES = ("ABSOLUTE", "MULTIPLIER")
# Live check, 2026-11-13: an ABSOLUTE budget_value is in minor units (raw 8000 read back as 8000 and was
# "$80.00"), so the conversion in encode_budget_schedule_specs is right; increases past 8 times the daily budget were refused.
_BUDGET_SCHEDULE_KEYS = ("time_start", "time_end", "budget_value", "budget_value_type")
MAX_BUDGET_SCHEDULE_SPECS = 50
_MIN_HIGH_DEMAND_SECONDS = 3 * 60 * 60
# The largest ABSOLUTE increase Meta accepted live: 8 times the daily budget (80.00 on 10.00).
_MAX_SCHEDULED_BUDGET_MULTIPLE = 8
# Meta refuses a high demand period that does not start and end on a quarter hour
# (subcode 3858205, "must be in a 15-minute interval (0, 15, 30, 45)"). Every UTC
# offset in use is a multiple of 15 minutes, so a whole number of 15-minute steps
# in Unix seconds is a quarter hour in the account's time zone too.
_QUARTER_HOUR_SECONDS = 15 * 60


def _enum_value(value: Any, allowed: tuple[str, ...], field_name: str, *, params_hint: bool = False) -> str:
    """Check one of Meta's documented values; case and surrounding spaces are forgiven."""
    text = value.strip().upper() if isinstance(value, str) else ""
    if text not in allowed:
        hint = (
            f" A value Meta added after v26.0 can be sent as {field_name} inside params instead."
            if params_hint
            else ""
        )
        raise ValidationError(f"{field_name} must be one of {list(allowed)}, the values Meta's v26.0 reference lists.{hint}")
    return text


def _nonblank_string_list(value: Any, field_name: str) -> list[str]:
    """Check a non-empty list of non-blank strings."""
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValidationError(f"{field_name} must be a list of non-blank strings, for example [\"day_parting\"].")
    if not value:
        raise ValidationError(f"{field_name} must not be empty; omit it instead.")
    return [item.strip() for item in value]


def _schedule_seconds(value: Any, field_name: str) -> int:
    """Read a high demand period bound (ISO 8601 with a UTC offset, or Unix seconds) as Unix seconds."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    parsed = _validate_adset_time(value, field_name) if isinstance(value, str) else None
    if parsed is None:
        raise ValidationError(f"{field_name} must be {_ADSET_TIME_FORMAT}.")
    return int(parsed.timestamp())


def check_budget_schedule_specs(
    specs: Any,
    *,
    daily_budget: float | None,
    lifetime_budget: float | None,
) -> list[dict[str, Any]]:
    """Validate scheduled budget increases before any network call; amounts stay in major units here."""
    _nonempty_object_list(specs, "budget_schedule_specs")
    if len(specs) > MAX_BUDGET_SCHEDULE_SPECS:
        raise ValidationError(f"budget_schedule_specs takes at most {MAX_BUDGET_SCHEDULE_SPECS} periods.")
    if lifetime_budget is not None:
        raise ValidationError("budget_schedule_specs works with a daily budget only, not lifetime_budget.")
    checked: list[dict[str, Any]] = []
    for index, spec in enumerate(specs):
        label = f"budget_schedule_specs[{index}]"
        # Counted, never quoted: a misplaced value (an email or a token) can arrive as a key.
        count = sum(1 for key in spec if key not in _BUDGET_SCHEDULE_KEYS)
        if count:
            raise ValidationError(
                f"{label} has {count} unknown {'key' if count == 1 else 'keys'} (not repeated here, since a "
                "misplaced value can arrive as a key). It takes only time_start, time_end, budget_value and "
                "budget_value_type (Meta supports one-time periods only)."
            )
        missing = [key for key in _BUDGET_SCHEDULE_KEYS if key not in spec]
        if missing:
            raise ValidationError(f"{label} is missing {', '.join(missing)}.")
        value_type = _enum_value(spec["budget_value_type"], BUDGET_SCHEDULE_VALUE_TYPES, f"{label}.budget_value_type")
        start = _schedule_seconds(spec["time_start"], f"{label}.time_start")
        end = _schedule_seconds(spec["time_end"], f"{label}.time_end")
        for bound, seconds in (("time_start", start), ("time_end", end)):
            if seconds % _QUARTER_HOUR_SECONDS:
                raise ValidationError(
                    f"{label}.{bound} must fall on a quarter hour (minute 0, 15, 30 or 45, zero seconds); "
                    "Meta refuses any other time for a budget increase."
                )
        if end - start < _MIN_HIGH_DEMAND_SECONDS:
            raise ValidationError(f"{label} must end at least 3 hours after it starts.")
        value = spec["budget_value"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValidationError(f"{label}.budget_value must be a number, not {type(value).__name__}.")
        if value_type == "ABSOLUTE":
            validate_positive_amount(value, field_name=f"{label}.budget_value")
            # Compared as decimals, so 8 times 0.1 is exactly 0.8.
            largest = None if daily_budget is None else _MAX_SCHEDULED_BUDGET_MULTIPLE * Decimal(str(daily_budget))
            if largest is not None and Decimal(str(value)) > largest:
                # No amount is repeated: a number typed here by mistake would reach the error and the log.
                raise ValidationError(
                    f"{label}.budget_value is more than 8 times daily_budget, and Meta allows an increase of "
                    "at most 8 times the daily budget. "
                    "budget_value is the increase in major units (20 means 20.00), not cents."
                )
        else:
            if value != value or value <= 0 or not float(value).is_integer():
                raise ValidationError(
                    f"{label}.budget_value must be a positive whole number for MULTIPLIER "
                    "(Meta's example: 140 means 140 percent)."
                )
            value = int(value)
        checked.append({"time_start": start, "time_end": end, "budget_value": value, "budget_value_type": value_type})
    return checked


def budget_schedule_needs_currency(checked: list[dict[str, Any]] | None) -> bool:
    """True when a checked schedule carries an absolute amount to convert."""
    return any(spec["budget_value_type"] == "ABSOLUTE" for spec in checked or [])


def encode_budget_schedule_specs(checked: list[dict[str, Any]], currency: str | None) -> list[dict[str, Any]]:
    """Convert absolute increases to Meta's minor units; multipliers are sent unchanged."""
    return [
        {
            **spec,
            "budget_value": to_minor_units(
                spec["budget_value"], currency, field_name=f"budget_schedule_specs[{index}].budget_value"
            ),
        }
        if spec["budget_value_type"] == "ABSOLUTE"
        else dict(spec)
        for index, spec in enumerate(checked)
    ]


def check_campaign_round_four_fields(named: dict[str, Any]) -> dict[str, Any]:
    """Validate create_campaign's later named fields before any network call; returns the values to send."""
    checked = dict(named)
    for key in ("is_skadnetwork_attribution", "is_using_l3_schedule"):
        if named[key] is not None:
            check_true_or_false(named[key], key)
    if named["campaign_optimization_type"] is not None:
        checked["campaign_optimization_type"] = _enum_value(
            named["campaign_optimization_type"], CAMPAIGN_OPTIMIZATION_TYPES, "campaign_optimization_type",
            params_hint=True,
        )
    if named["iterative_split_test_configs"] is not None:
        _nonempty_object_list(named["iterative_split_test_configs"], "iterative_split_test_configs")
    if named["topline_id"] is not None:
        _graph_id(named["topline_id"], "topline_id")
    return checked


_BUDGET_SHARING = "is_adset_budget_sharing_enabled"
_BUDGET_SHARING_DEFAULT_REASON = (
    "Meta requires true or false here for a campaign without a campaign budget; false keeps each ad set on its "
    "own budget, which is how campaigns behaved before Meta added sharing, and passing true lets ad sets share "
    "up to 20 percent of their budgets."
)

# Meta accepts a campaign's start_time and stop_time and may store neither: the
# campaign's schedule comes from its ad sets (live, 2026-11-13). An unset start
# reads back as a time at or before 1970-01-01, such as 1969-12-31T18:59:59-0500.
_CAMPAIGN_SCHEDULE_FIELDS = ("start_time", "stop_time")
_UNSET_TIME_BEFORE = datetime(1970, 1, 2, tzinfo=timezone.utc)


def _schedule_instant(value: Any) -> datetime | None:
    """A schedule time as an instant (ISO 8601 with an offset, or Unix seconds); None when it is neither."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        try:
            return datetime.fromtimestamp(int(text), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    parsed = _parse_iso_time(text)
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _is_unset_time(instant: datetime | None) -> bool:
    return instant is not None and instant < _UNSET_TIME_BEFORE


async def _read_campaign_schedule(client: Any, campaign_id: Any) -> dict[str, Any] | None:
    """Read a campaign's stored start and stop times after a write; None when the read fails.

    The write has already succeeded here, so nothing in this function may raise.
    """
    if campaign_id in (None, ""):
        return None
    try:
        stored = await client.get_object(str(campaign_id), fields=list(_CAMPAIGN_SCHEDULE_FIELDS))
    except Exception:  # A failed read-back must not turn a successful write into an error.
        return None
    # An answer about a different campaign does not say what this one holds: not read back.
    if names_other_object(campaign_id, stored):
        return None
    return stored if isinstance(stored, dict) else None


def refuse_read_about_other_object(requested_id: Any, answer: Any, *, read: str, needed_for: str) -> None:
    """Stop before a write that depends on a read whose answer names a different object.

    Only an explicit, readable, different id stops the write (names_other_object): the same id
    as text or a number, act_123 for 123, or an answer with no id passes unchanged.
    """
    if names_other_object(requested_id, answer):
        raise MetaApiError(
            message=(
                f"Meta's answer to the read of {read} {requested_id} was about a different object "
                f"({answer.get('id')}), so it was not used for {needed_for} and nothing was changed."
            )
        )


def _campaign_schedule_report(sent: dict[str, Any], stored: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """Compare the schedule times sent with what Meta stored, as instants.

    Returns the response fields to add (stored_schedule and warnings) and the sent
    keys Meta is not known to hold: not stored, or not known because the read failed.
    """
    if stored is None:
        names = " and ".join(sent)
        warning = (
            f"{names}: Meta accepted the request, but the times it stored could not be read back. Meta takes a "
            "campaign's schedule from its ad sets and may not store these; check with get_campaign, and set "
            "start and end times on the ad sets."
        )
        return {"warnings": [warning]}, list(sent)
    shown = {}
    for key in _CAMPAIGN_SCHEDULE_FIELDS:
        value = stored.get(key)
        shown[key] = None if value in (None, "") or _is_unset_time(_schedule_instant(value)) else value
    missing = []
    uncomparable = []
    for key, value in sent.items():
        sent_at = _schedule_instant(value)
        if shown[key] is None:
            if not _is_unset_time(sent_at):
                missing.append(key)
            continue
        held = _schedule_instant(shown[key])
        if sent_at is None or held is None:
            # A time inside params is sent as given and may carry no time zone, so it cannot
            # be compared with what Meta holds. Not comparable is not the same as stored.
            uncomparable.append(key)
        elif held != sent_at:
            missing.append(key)
    fields: dict[str, Any] = {"stored_schedule": shown}
    warnings = []
    if missing:
        names = " and ".join(missing)
        what = "this time" if len(missing) == 1 else "these times"
        warnings.append(
            f"{names}: Meta accepted the request but did not store {what}. A campaign's schedule comes from its "
            "ad sets, so set start and end times on the ad sets (create_ad_set or update_adset); stored_schedule "
            "shows what Meta holds."
        )
    if uncomparable:
        names = " and ".join(uncomparable)
        what = "this time" if len(uncomparable) == 1 else "these times"
        warnings.append(
            f"{names}: {what} has no time zone or could not be read, so it cannot be compared with what Meta "
            "holds. stored_schedule shows what Meta holds; a campaign's schedule comes from its ad sets, so set "
            "start and end times on the ad sets, with a UTC offset."
        )
    if warnings:
        fields["warnings"] = warnings
    return fields, missing + uncomparable


_ROTATION_PAIR = ("time_based_ad_rotation_id_blocks", "time_based_ad_rotation_intervals")


def _check_ad_rotation(blocks: Any, intervals: Any, params: dict[str, Any] | None) -> list[int] | None:
    """Check time-based ad rotation: one block of ad ids for each date range.

    When one half is named and the other is inside params, the pair is checked
    as it will be sent, with the params half read from params by the same rules.
    The params half is sent as given, so its start times must already be Unix
    seconds. A call with both halves inside params is not checked here. Returns
    the named start times as Unix seconds, or None when they were not named.
    """
    if blocks is None and intervals is None:
        return None
    blocks_key, intervals_key = _ROTATION_PAIR
    params = params or {}
    given = {blocks_key: blocks, intervals_key: intervals}
    if any(value is None and key not in params for key, value in given.items()):
        raise ValidationError(
            "time_based_ad_rotation_id_blocks and time_based_ad_rotation_intervals go together: "
            "one block of ad ids for each date range, each range starting at the matching time."
        )
    blocks_label = blocks_key if blocks is not None else f"{blocks_key} inside params"
    intervals_label = intervals_key if intervals is not None else f"{intervals_key} inside params"
    sent_blocks = blocks if blocks is not None else params[blocks_key]
    sent_intervals = intervals if intervals is not None else params[intervals_key]
    if (
        not isinstance(sent_blocks, list)
        or not sent_blocks
        or any(not isinstance(block, list) or not block or not all(map(_is_graph_id, block)) for block in sent_blocks)
    ):
        raise ValidationError(
            f'{blocks_label} must be a non-empty list of non-empty lists of Meta ad ids, '
            'for example [["11"], ["12", "13"]].'
        )
    if not isinstance(sent_intervals, list) or len(sent_intervals) < 2:
        raise ValidationError(
            f"{intervals_label} needs at least two start times; Meta says the first "
            "should match the campaign start time."
        )
    if intervals is None and any(
        isinstance(value, bool) or not (isinstance(value, int) or (isinstance(value, str) and value.isdigit()))
        for value in sent_intervals
    ):
        raise ValidationError(
            f"{intervals_label} is sent as given, so its start times must be Unix seconds. "
            "Give time_based_ad_rotation_intervals as the named parameter to use ISO 8601 times."
        )
    seconds = [
        _schedule_seconds(value, f"{intervals_key}[{index}]{'' if intervals is not None else ' inside params'}")
        for index, value in enumerate(sent_intervals)
    ]
    if any(later <= earlier for earlier, later in zip(seconds, seconds[1:])):
        raise ValidationError(f"{intervals_label} must be in increasing order.")
    if len(sent_blocks) != len(seconds):
        raise ValidationError(
            "time_based_ad_rotation_id_blocks needs one block of ad ids for each date range: "
            f"{len(sent_blocks)} blocks for {len(seconds)} start times."
        )
    return seconds if intervals is not None else None


def check_adset_round_four_fields(named: dict[str, Any], params: dict[str, Any] | None) -> dict[str, Any]:
    """Validate create_ad_set's later named fields before any network call; returns the values to send.

    None of these is money: the percentages and impression counts are sent unchanged.
    """
    checked = dict(named)
    for key in ("existing_customer_budget_percentage", "min_budget_spend_percentage", "max_budget_spend_percentage"):
        if named[key] is not None:
            check_whole_number(named[key], key, minimum=0, maximum=100)
    low, high = named["min_budget_spend_percentage"], named["max_budget_spend_percentage"]
    # One bound named and the other inside params: compare the pair as it will be sent.
    for bound, key in ((low, "min_budget_spend_percentage"), (high, "max_budget_spend_percentage")):
        other = "max_budget_spend_percentage" if key == "min_budget_spend_percentage" else "min_budget_spend_percentage"
        if bound is not None and named[other] is None and params and other in params:
            value = check_whole_number(params[other], f"{other} inside params", minimum=0, maximum=100)
            low, high = (bound, value) if key == "min_budget_spend_percentage" else (value, bound)
    if low is not None and high is not None and low > high:
        raise ValidationError("min_budget_spend_percentage must not be more than max_budget_spend_percentage.")
    for key in ("daily_imps", "lifetime_imps"):
        if named[key] is not None:
            check_whole_number(named[key], key, minimum=1)
    for key, allowed in (
        ("multi_optimization_goal_weight", ADSET_MULTI_OPTIMIZATION_GOAL_WEIGHTS),
        ("tune_for_category", ADSET_TUNE_FOR_CATEGORIES),
    ):
        if named[key] is not None:
            checked[key] = _enum_value(named[key], allowed, key, params_hint=True)
    if named["is_incremental_attribution_enabled"] is not None:
        check_true_or_false(named["is_incremental_attribution_enabled"], "is_incremental_attribution_enabled")
    if named["campaign_attribution"] is not None:
        if not isinstance(named["campaign_attribution"], str) or not named["campaign_attribution"].strip():
            raise ValidationError("campaign_attribution must not be blank; Meta's examples are SKAN and AEM.")
        checked["campaign_attribution"] = named["campaign_attribution"].strip()
    for key in ("value_rule_set_id", "rf_prediction_id"):
        if named[key] is not None:
            _graph_id(named[key], key)
    for key in ("placement_soft_opt_out", "brand_safety_config"):
        if named[key] is not None:
            _nonempty_object(named[key], key)
    sequence = named["creative_sequence"]
    # An empty list is valid: Meta's Reservation guide says a zero-length creative_sequence means no sequencing.
    if sequence is not None and (not isinstance(sequence, list) or not all(map(_is_graph_id, sequence))):
        raise ValidationError(
            'creative_sequence must be a list of Meta ad ids, for example ["11", "12"], or [] for no sequencing.'
        )
    rotation = _check_ad_rotation(named[_ROTATION_PAIR[0]], named[_ROTATION_PAIR[1]], params)
    if rotation is not None:
        checked["time_based_ad_rotation_intervals"] = rotation
    return checked


@mcp_server.tool()
async def create_campaign(
    account_id: str,
    name: str,
    objective: str,
    status: str = "PAUSED",
    special_ad_categories: StringList | None = None,
    daily_budget: CurrencyAmount | None = None,
    lifetime_budget: CurrencyAmount | None = None,
    buying_type: str | None = None,
    bid_strategy: str | None = None,
    validate_only: bool = False,
    params: dict[str, Any] | None = None,
    spend_cap: StrictCurrencyAmount | None = None,
    start_time: ScheduleTime | None = None,
    stop_time: ScheduleTime | None = None,
    promoted_object: dict[str, Any] | None = None,
    special_ad_category_country: StringList | None = None,
    adlabels: list[dict[str, Any]] | None = None,
    budget_schedule_specs: list[dict[str, Any]] | None = None,
    is_skadnetwork_attribution: bool | None = None,
    campaign_optimization_type: str | None = None,
    is_using_l3_schedule: bool | None = None,
    iterative_split_test_configs: list[dict[str, Any]] | None = None,
    topline_id: GraphId | None = None,
    is_adset_budget_sharing_enabled: bool | None = None,
) -> dict[str, Any]:
    """Use this when the user wants to create a new campaign shell before adding ad sets or ads. Budgets and spend_cap are in major units of the account currency (Meta's spend cap minimum is about 100 USD). Without a campaign budget, is_adset_budget_sharing_enabled is sent as false (each ad set keeps its own budget) unless given; true lets ad sets share up to 20 percent of their budgets. start_time and stop_time take an ISO 8601 time with a UTC offset or Unix seconds; Meta takes a campaign's schedule from its ad sets and may not store these, so a real create reads them back into stored_schedule and warns when they were not stored. special_ad_category_country lists two-letter country codes. adlabels is a list of {"name": ...} or {"id": ...}. is_skadnetwork_attribution true makes an iOS 14 SKAdNetwork campaign; campaign_optimization_type is NONE or ICO_ONLY; is_using_l3_schedule, iterative_split_test_configs (a list of objects) and topline_id (a numeric id) are sent as Meta's fields of those names. budget_schedule_specs schedules budget increases for busy periods (daily budgets only, at most 50 periods of at least 3 hours, account permission required): each item has time_start and time_end (on a quarter hour; ISO 8601 with a UTC offset, or Unix seconds; sent as Unix seconds), budget_value_type MULTIPLIER or ABSOLUTE, and budget_value: for MULTIPLIER a whole number sent unchanged (Meta's example: 140 means 140 percent), for ABSOLUTE the increase in major units of the account currency, at most 8 times the daily budget. A named parameter and the same key inside params cannot both be given. daily_budget, lifetime_budget and spend_cap are refused inside params, where Meta would read them in minor units; use the named parameters."""
    named_later = {
        "is_skadnetwork_attribution": is_skadnetwork_attribution,
        "campaign_optimization_type": campaign_optimization_type,
        "is_using_l3_schedule": is_using_l3_schedule,
        "iterative_split_test_configs": iterative_split_test_configs,
        "topline_id": topline_id,
    }
    reject_named_and_params(
        {
            "spend_cap": spend_cap,
            "start_time": start_time,
            "stop_time": stop_time,
            "promoted_object": promoted_object,
            "special_ad_category_country": special_ad_category_country,
            "adlabels": adlabels,
            "budget_schedule_specs": budget_schedule_specs,
            **named_later,
            _BUDGET_SHARING: is_adset_budget_sharing_enabled,
        },
        params,
        money=("spend_cap", "budget_schedule_specs"),
    )
    reject_money_in_params(params, _CAMPAIGN_MONEY_FIELDS)
    named_later = check_campaign_round_four_fields(named_later)
    if is_adset_budget_sharing_enabled is not None:
        check_true_or_false(is_adset_budget_sharing_enabled, _BUDGET_SHARING)
    if daily_budget is not None and lifetime_budget is not None:
        raise ValidationError("Provide at most one of daily_budget or lifetime_budget.")
    for field_name, value in (
        ("daily_budget", daily_budget),
        ("lifetime_budget", lifetime_budget),
        ("spend_cap", spend_cap),
    ):
        if value is not None:
            validate_positive_amount(value, field_name=field_name)
    new_start = _validate_adset_time(start_time, "start_time")
    new_stop = _validate_adset_time(stop_time, "stop_time")
    # One bound named and the other inside params: compare the pair as it will be sent.
    new_start = new_start or params_half_of_time_pair(stop_time, params, "start_time")
    new_stop = new_stop or params_half_of_time_pair(start_time, params, "stop_time")
    if new_start is not None and new_stop is not None and new_stop <= new_start:
        raise ValidationError("stop_time must be after start_time.")
    if promoted_object is not None and not promoted_object:
        raise ValidationError("promoted_object must not be empty; omit it instead.")
    countries = None
    if special_ad_category_country is not None:
        if not special_ad_category_country:
            raise ValidationError("special_ad_category_country must not be empty; omit it instead.")
        countries = [str(code).strip().upper() for code in special_ad_category_country]
        if any(len(code) != 2 or not code.isalpha() for code in countries):
            raise ValidationError("special_ad_category_country takes two-letter country codes such as US or CA.")
    if adlabels is not None:
        validate_adlabels(adlabels)
    schedule = (
        None
        if budget_schedule_specs is None
        else check_budget_schedule_specs(
            budget_schedule_specs, daily_budget=daily_budget, lifetime_budget=lifetime_budget
        )
    )
    payload: dict[str, Any] = {
        "name": name,
        "objective": objective,
        "status": status,
        "special_ad_categories": special_ad_categories or [],
        "buying_type": buying_type or OMIT,
        "bid_strategy": bid_strategy or OMIT,
        "daily_budget": OMIT,
        "lifetime_budget": OMIT,
    }
    # New named fields join the payload only when given, so a call that puts
    # them in params (as callers did before they existed) is sent unchanged.
    for key, value in (
        ("spend_cap", spend_cap),
        ("start_time", start_time),
        ("stop_time", stop_time),
        ("promoted_object", promoted_object),
        ("special_ad_category_country", countries),
        ("adlabels", adlabels),
        ("budget_schedule_specs", schedule),
        *named_later.items(),
        (_BUDGET_SHARING, is_adset_budget_sharing_enabled),
    ):
        if value is not None:
            payload[key] = value
    # Meta refuses a campaign without a campaign budget unless this choice is sent
    # (live, 2026-11-13: code 100, subcode 4834011). Budgets cannot be inside params.
    sharing_defaulted = (
        daily_budget is None
        and lifetime_budget is None
        and is_adset_budget_sharing_enabled is None
        and _BUDGET_SHARING not in (params or {})
    )
    if sharing_defaulted:
        payload[_BUDGET_SHARING] = False
    add_validate_only(payload, validate_only=validate_only)
    merge_graph_payload(payload, params)
    client = get_graph_api_client()
    account_id = normalize_account_id(account_id)
    currency = None
    if (
        any(value is not None for value in (daily_budget, lifetime_budget, spend_cap))
        or budget_schedule_needs_currency(schedule)
    ):
        currency = await resolve_account_currency(client, account_id)
    _encode_budget_field(payload, "daily_budget", daily_budget, currency=currency)
    _encode_budget_field(payload, "lifetime_budget", lifetime_budget, currency=currency)
    if spend_cap is not None:
        payload["spend_cap"] = to_minor_units(spend_cap, currency, field_name="spend_cap")
    if schedule is not None:
        payload["budget_schedule_specs"] = encode_budget_schedule_specs(schedule, currency)
    data = merge_graph_payload(payload, params)
    result = await client.create_edge_object(account_id, "campaigns", data=data)
    response = creation_response(
        action="create_campaign",
        target={"account_id": account_id},
        result=result,
        validate_only=validate_only,
    )
    if sharing_defaulted:
        response["defaults_applied"] = {
            _BUDGET_SHARING: {"value": False, "reason": _BUDGET_SHARING_DEFAULT_REASON},
        }
    sent_schedule = {key: data[key] for key in _CAMPAIGN_SCHEDULE_FIELDS if key in data}
    if sent_schedule and not validate_only:
        # Only the new campaign's own id is read back: a value that is not an id, or the account's
        # id, would read some other object's times as this campaign's (new_object_id). Unresolved,
        # nothing is read and the warning says the times could not be read back.
        new_id = new_object_id(result.get("id"), known=(account_id,)) if isinstance(result, dict) else None
        stored = await _read_campaign_schedule(client, new_id)
        response.update(_campaign_schedule_report(sent_schedule, stored)[0])
    return response


@mcp_server.tool()
@rehearsable
async def update_campaign(
    campaign_id: str,
    name: str | None = None,
    status: str | None = None,
    objective: str | None = None,
    daily_budget: CurrencyAmount | None = None,
    lifetime_budget: CurrencyAmount | None = None,
    params: dict[str, Any] | None = None,
    spend_cap: StrictCurrencyAmount | None = None,
    start_time: ScheduleTime | None = None,
    stop_time: ScheduleTime | None = None,
    adlabels: list[dict[str, Any]] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Use this when the user already has a campaign id and wants to change core campaign settings. Budgets and spend_cap are in major units of the account currency (Meta's spend cap minimum is about 100 USD). start_time and stop_time take an ISO 8601 time with a UTC offset or Unix seconds; one given alone is checked against the stored other one. Meta takes a campaign's schedule from its ad sets and may not store these, so after the update they are read back into stored_schedule, and a time Meta did not store is listed under sent, not current, with a warning. adlabels (a list of {"name": ...} or {"id": ...}) replaces the campaign's whole label set, so include any label to keep; an empty list removes every label. The prior value of each named field is returned in previous. A named parameter and the same key inside params cannot both be given. daily_budget, lifetime_budget and spend_cap are refused inside params, where Meta would read them in minor units; use the named parameters. dry_run returns what would be sent and sends nothing."""
    named = {"spend_cap": spend_cap, "start_time": start_time, "stop_time": stop_time, "adlabels": adlabels}
    reject_named_and_params(named, params, money=("spend_cap",))
    reject_money_in_params(params, _CAMPAIGN_MONEY_FIELDS)
    if daily_budget is not None and lifetime_budget is not None:
        raise ValidationError("Provide at most one of daily_budget or lifetime_budget.")
    for field_name, value in (
        ("daily_budget", daily_budget),
        ("lifetime_budget", lifetime_budget),
        ("spend_cap", spend_cap),
    ):
        if value is not None:
            validate_positive_amount(value, field_name=field_name)
    new_start = _validate_adset_time(start_time, "start_time")
    new_stop = _validate_adset_time(stop_time, "stop_time")
    # One bound named and the other inside params: compare the pair as it will be
    # sent, not against the stored bound the params value replaces.
    params_start = params_half_of_time_pair(stop_time, params, "start_time")
    params_stop = params_half_of_time_pair(start_time, params, "stop_time")
    new_start = new_start or params_start
    new_stop = new_stop or params_stop
    if new_start is not None and new_stop is not None and new_stop <= new_start:
        raise ValidationError("stop_time must be after start_time.")
    if adlabels is not None:
        validate_adlabels(adlabels)
    if all(
        value is None
        for value in (name, status, objective, daily_budget, lifetime_budget, *named.values())
    ) and not params:
        raise ValidationError("At least one field must be provided for update_campaign.")
    payload: dict[str, Any] = {
        "name": name if name is not None else OMIT,
        "status": status if status is not None else OMIT,
        "objective": objective if objective is not None else OMIT,
        "daily_budget": OMIT,
        "lifetime_budget": OMIT,
    }
    # New named fields join the payload and the pre-read only when given, so a
    # call that puts them in params (as callers did before) is sent unchanged.
    named_given = [key for key, value in named.items() if value is not None]
    for key in named_given:
        payload[key] = named[key]
    merge_graph_payload(payload, params)
    other_bound = None
    if start_time is not None and stop_time is None and params_stop is None:
        other_bound = "stop_time"
    elif stop_time is not None and start_time is None and params_start is None:
        other_bound = "start_time"
    extra_reads = [*named_given, *([other_bound] if other_bound else [])]
    client = get_graph_api_client()
    previous = await client.get_object(
        campaign_id,
        fields=[
            "id",
            "account_id",
            "name",
            "status",
            "objective",
            "daily_budget",
            "lifetime_budget",
            *extra_reads,
        ],
    )
    # The read decides the write when it supplies the currency for an amount to send or the
    # stored other bound; when it only supplies previous, it is shown as read.
    if other_bound or any(value is not None for value in (daily_budget, lifetime_budget, spend_cap)):
        refuse_read_about_other_object(
            campaign_id, previous, read="campaign",
            needed_for="its account currency or stored schedule",
        )
    stored = _stored_adset_time(previous.get(other_bound)) if other_bound else None
    if stored is not None and other_bound == "stop_time" and new_start is not None and new_start >= stored:
        raise ValidationError(
            f"start_time must be before the campaign's stored stop_time {previous.get('stop_time')}; "
            "nothing was changed. Pass a later stop_time as well."
        )
    if stored is not None and other_bound == "start_time" and new_stop is not None and new_stop <= stored:
        raise ValidationError(
            f"stop_time must be after the campaign's stored start_time {previous.get('start_time')}; "
            "nothing was changed."
        )
    has_money = any(
        value is not None
        for value in (
            daily_budget,
            lifetime_budget,
            previous.get("daily_budget"),
            previous.get("lifetime_budget"),
            spend_cap,
        )
    )
    currency = (
        await resolve_account_currency(client, previous.get("account_id"))
        if has_money
        else None
    )
    current: dict[str, Any] = {}
    if name is not None:
        current["name"] = name
    if status is not None:
        current["status"] = status
    if objective is not None:
        current["objective"] = objective
    _encode_budget_field(payload, "daily_budget", daily_budget, currency=currency)
    _encode_budget_field(payload, "lifetime_budget", lifetime_budget, currency=currency)
    if daily_budget is not None:
        current["daily_budget"] = daily_budget
    if lifetime_budget is not None:
        current["lifetime_budget"] = lifetime_budget
    if spend_cap is not None:
        payload["spend_cap"] = to_minor_units(spend_cap, currency, field_name="spend_cap")
    for key in named_given:
        current[key] = named[key]
    payload = merge_graph_payload(payload, params)
    if params:
        current.update(params)
    previous_response = {
        "name": previous.get("name"),
        "status": previous.get("status"),
        "objective": previous.get("objective"),
        "daily_budget": from_minor_units(
            previous.get("daily_budget"), currency, field_name="daily_budget"
        ),
        "lifetime_budget": from_minor_units(
            previous.get("lifetime_budget"), currency, field_name="lifetime_budget"
        ),
    }
    unavailable: dict[str, str] = {}
    incomplete: dict[str, str] = {}
    for key in named_given:
        if key not in previous:
            previous_response[key] = None
            unavailable[key] = _OMITTED_PREVIOUS
        elif key == "spend_cap":
            previous_response[key] = from_minor_units(previous.get(key), currency, field_name=key)
        elif key == "adlabels":
            previous_response[key], note = read_adlabels(previous.get(key))
            if note:
                incomplete[key] = note
        else:
            previous_response[key] = previous.get(key)
    # A rehearsal stops at the update below; it shows what was read, in the real response's form.
    attach(previous=previous_response)
    if unavailable:
        attach(previous_unavailable=unavailable)
    if incomplete:
        attach(previous_incomplete=incomplete)
    if any(value is not None for value in (daily_budget, lifetime_budget, spend_cap)):
        attach(money_units=dry_run_money_units(currency))
    await client.update_object(campaign_id, data=payload)
    sent_schedule = {key: payload[key] for key in _CAMPAIGN_SCHEDULE_FIELDS if key in payload}
    schedule_fields: dict[str, Any] = {}
    if sent_schedule:
        stored = await _read_campaign_schedule(client, campaign_id)
        schedule_fields, missing = _campaign_schedule_report(sent_schedule, stored)
        # A time Meta did not store is not the campaign's current value: it is shown under sent.
        if missing:
            schedule_fields["sent"] = {key: current.pop(key) for key in missing}
    response = mutation_response(
        action="update_campaign",
        target={"campaign_id": campaign_id},
        previous=previous_response,
        current=current,
    )
    response.update(schedule_fields)
    if unavailable:
        response["previous_unavailable"] = unavailable
    if incomplete:
        response["previous_incomplete"] = incomplete
    if spend_cap is not None:
        response["money_units"] = f"major units of the ad account currency ({currency})"
    return response


# Read under a rehearsal only, to show what a delete would remove: a short subset of the
# fields get_campaign requests by default.
_DELETE_PREVIEW_FIELDS = ["id", "name", "status", "effective_status", "account_id"]


@mcp_server.tool()
@rehearsable
async def delete_campaign(campaign_id: str, dry_run: bool = False) -> dict[str, Any]:
    """Use this only when the user explicitly wants to delete a campaign rather than pause it. dry_run reads the object and deletes nothing."""
    client = get_graph_api_client()
    if rehearsing():
        attach(previous=await client.get_object(campaign_id, fields=_DELETE_PREVIEW_FIELDS))
    result = await client.delete_object(campaign_id)
    return {
        "ok": True,
        "action": "delete_campaign",
        "target": {"campaign_id": campaign_id},
        "result": result,
    }


@mcp_server.tool()
async def create_ad_set(
    account_id: str,
    campaign_id: str,
    name: str,
    billing_event: str,
    optimization_goal: str,
    targeting: dict[str, Any],
    status: str = "PAUSED",
    bid_amount: CurrencyAmount | None = None,
    bid_strategy: str | None = None,
    bid_constraints: BidConstraints | None = None,
    daily_budget: CurrencyAmount | None = None,
    lifetime_budget: CurrencyAmount | None = None,
    promoted_object: dict[str, Any] | None = None,
    start_time: ScheduleTime | None = None,
    end_time: ScheduleTime | None = None,
    validate_only: bool = False,
    params: dict[str, Any] | None = None,
    frequency_control_specs: list[dict[str, Any]] | None = None,
    attribution_spec: list[dict[str, Any]] | None = None,
    adset_schedule: list[dict[str, Any]] | None = None,
    daily_spend_cap: StrictCurrencyAmount | None = None,
    lifetime_spend_cap: StrictCurrencyAmount | None = None,
    daily_min_spend_target: StrictCurrencyAmount | None = None,
    lifetime_min_spend_target: StrictCurrencyAmount | None = None,
    dsa_beneficiary: str | None = None,
    dsa_payor: str | None = None,
    adlabels: list[dict[str, Any]] | None = None,
    destination_type: str | None = None,
    pacing_type: StringList | None = None,
    is_dynamic_creative: bool | None = None,
    optimization_sub_event: str | None = None,
    budget_schedule_specs: list[dict[str, Any]] | None = None,
    existing_customer_budget_percentage: WholeNumber | None = None,
    multi_optimization_goal_weight: str | None = None,
    is_incremental_attribution_enabled: bool | None = None,
    campaign_attribution: str | None = None,
    tune_for_category: str | None = None,
    value_rule_set_id: GraphId | None = None,
    placement_soft_opt_out: dict[str, Any] | None = None,
    creative_sequence: AdIdList | None = None,
    time_based_ad_rotation_id_blocks: list[list[GraphId]] | None = None,
    time_based_ad_rotation_intervals: list[WholeNumber | str] | None = None,
    rf_prediction_id: GraphId | None = None,
    daily_imps: WholeNumber | None = None,
    lifetime_imps: WholeNumber | None = None,
    min_budget_spend_percentage: WholeNumber | None = None,
    max_budget_spend_percentage: WholeNumber | None = None,
    brand_safety_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create or validate an ad set with targeting, budget, bid strategy, and bid constraints. Budgets, bids, spend caps and minimum spend targets are in major units of the account currency; a minimum spend target of 0 removes it; daily caps and targets need a daily campaign budget, lifetime ones a lifetime campaign budget. destination_type says where ads send people (for example WEBSITE, MESSENGER, WHATSAPP, INSTAGRAM_DIRECT, ON_POST, INSTAGRAM_PROFILE, or PHONE_CALL for call ads); messaging and profile goals need it. frequency_control_specs, attribution_spec and adset_schedule are Meta's lists of objects; adset_schedule (day parting) needs a lifetime budget and the pacing_type parameter set to ["day_parting"]. is_dynamic_creative true makes a dynamic creative ad set (one ad, dynamic creative only). optimization_sub_event refines the goal, for example VIDEO_SOUND_ON. budget_schedule_specs schedules budget increases for busy periods (daily budgets only, at most 50 periods of at least 3 hours): each item has time_start and time_end (on a quarter hour; ISO 8601 with a UTC offset, or Unix seconds; sent as Unix seconds), budget_value_type MULTIPLIER or ABSOLUTE, and budget_value: for MULTIPLIER a whole number sent unchanged (Meta's example: 140 means 140 percent), for ABSOLUTE the increase in major units of the account currency, at most 8 times the daily budget. dsa_beneficiary and dsa_payor name who benefits from and who pays for ads shown in the EU. existing_customer_budget_percentage, min_budget_spend_percentage and max_budget_spend_percentage are whole percentages from 0 to 100; daily_imps and lifetime_imps are impression counts for FIXED_CPM campaigns; multi_optimization_goal_weight is UNDEFINED, BALANCED, PREFER_INSTALL or PREFER_EVENT; tune_for_category is a special ad category such as HOUSING; is_incremental_attribution_enabled turns on incremental attribution; campaign_attribution is the app attribution type, for example SKAN or AEM; value_rule_set_id attaches a value rule set and sends value_rules_applied true with it; rf_prediction_id is a reach and frequency prediction id; creative_sequence lists ad ids in the order to show them ([] means no sequencing); time_based_ad_rotation_id_blocks (lists of ad ids) and time_based_ad_rotation_intervals (at least two range start times, ISO 8601 with a UTC offset or Unix seconds; sent as Unix seconds) go together, one block per range, and are checked as a pair even when one of them is inside params (where start times must already be Unix seconds); placement_soft_opt_out and brand_safety_config are Meta's objects. start_time and end_time (ISO 8601 text, or whole Unix seconds as a number or digits; end_time 0 means no end) are sent as given; one without a UTC offset (2026-11-27T00:00:00) leaves Meta to choose the time zone, so the response adds warnings and, after a real create, stored_schedule with the times Meta stored. Give an offset, for example 2026-11-27T00:00:00-05:00. A named parameter and the same key inside params cannot both be given. Budgets, bids, spend caps and minimum spend targets are refused inside params, where Meta would read them in minor units; use the named parameters."""
    # A login in a web address would be stored on the ad set and shown back; refused before anything else.
    _refuse_payload_url_logins(promoted_object=promoted_object, params=params)
    named_spend = {
        "daily_spend_cap": daily_spend_cap,
        "lifetime_spend_cap": lifetime_spend_cap,
        "daily_min_spend_target": daily_min_spend_target,
        "lifetime_min_spend_target": lifetime_min_spend_target,
    }
    named_other = {
        "frequency_control_specs": frequency_control_specs,
        "attribution_spec": attribution_spec,
        "adset_schedule": adset_schedule,
    }
    named_delivery = {
        "destination_type": destination_type,
        "pacing_type": pacing_type,
        "is_dynamic_creative": is_dynamic_creative,
        "optimization_sub_event": optimization_sub_event,
        "budget_schedule_specs": budget_schedule_specs,
    }
    named_later = {
        "existing_customer_budget_percentage": existing_customer_budget_percentage,
        "multi_optimization_goal_weight": multi_optimization_goal_weight,
        "is_incremental_attribution_enabled": is_incremental_attribution_enabled,
        "campaign_attribution": campaign_attribution,
        "tune_for_category": tune_for_category,
        "value_rule_set_id": value_rule_set_id,
        "placement_soft_opt_out": placement_soft_opt_out,
        "creative_sequence": creative_sequence,
        "time_based_ad_rotation_id_blocks": time_based_ad_rotation_id_blocks,
        "time_based_ad_rotation_intervals": time_based_ad_rotation_intervals,
        "rf_prediction_id": rf_prediction_id,
        "daily_imps": daily_imps,
        "lifetime_imps": lifetime_imps,
        "min_budget_spend_percentage": min_budget_spend_percentage,
        "max_budget_spend_percentage": max_budget_spend_percentage,
        "brand_safety_config": brand_safety_config,
    }
    reject_named_and_params(
        {
            **named_other, **named_spend, "dsa_beneficiary": dsa_beneficiary, "dsa_payor": dsa_payor,
            "adlabels": adlabels, **named_delivery, **named_later,
        },
        params,
        money=(*_ADSET_SPEND_FIELDS, "budget_schedule_specs"),
    )
    reject_money_in_params(params, ("bid_amount", "daily_budget", "lifetime_budget", *_ADSET_SPEND_FIELDS))
    named_later = check_adset_round_four_fields(named_later, params)
    if value_rule_set_id is not None and "value_rules_applied" not in (params or {}):
        # Meta's value rules guide sends value_rules_applied true with the rule set id on creation.
        named_later["value_rules_applied"] = True
    if daily_budget is not None and lifetime_budget is not None:
        raise ValidationError("Provide at most one of daily_budget or lifetime_budget.")
    for field_name, value in (
        ("bid_amount", bid_amount),
        ("daily_budget", daily_budget),
        ("lifetime_budget", lifetime_budget),
        *named_spend.items(),
    ):
        if value is not None:
            # Meta documents 0 as the way to remove a minimum spend target.
            validate_positive_amount(value, field_name=field_name, allow_zero=field_name in _ADSET_MIN_SPEND_FIELDS)
    # No local bid_strategy is needed with bid_constraints: an ad set takes its campaign's
    # strategy. When neither has one, Meta's own error gets _NO_BID_STRATEGY_HINT below.
    for field_name, value in (("start_time", start_time), ("end_time", end_time)):
        # Text is sent as given (a time without a zone gets a warning); a number is
        # whole Unix seconds, checked like every other schedule time; true and false are refused.
        if isinstance(value, int):
            _validate_adset_time(value, field_name)
    for field_name, value in named_other.items():
        if value is not None:
            _nonempty_object_list(value, field_name)
    for field_name, value in (("dsa_beneficiary", dsa_beneficiary), ("dsa_payor", dsa_payor)):
        if value is not None:
            _nonblank_text(value, field_name)
    if adlabels is not None:
        validate_adlabels(adlabels)
    if destination_type is not None:
        named_delivery["destination_type"] = _enum_value(
            destination_type, ADSET_DESTINATION_TYPES, "destination_type", params_hint=True
        )
    if pacing_type is not None:
        named_delivery["pacing_type"] = _nonblank_string_list(coerce_csv_string_list(pacing_type), "pacing_type")
    if is_dynamic_creative is not None and not isinstance(is_dynamic_creative, bool):
        raise ValidationError("is_dynamic_creative must be true or false.")
    if optimization_sub_event is not None:
        named_delivery["optimization_sub_event"] = _enum_value(
            optimization_sub_event, ADSET_OPTIMIZATION_SUB_EVENTS, "optimization_sub_event", params_hint=True
        )
    schedule = (
        None
        if budget_schedule_specs is None
        else check_budget_schedule_specs(
            budget_schedule_specs, daily_budget=daily_budget, lifetime_budget=lifetime_budget
        )
    )
    named_delivery["budget_schedule_specs"] = schedule
    validate_targeting_placements(targeting)
    payload: dict[str, Any] = {
        "campaign_id": campaign_id,
        "name": name,
        "billing_event": billing_event,
        "optimization_goal": optimization_goal,
        "targeting": targeting,
        "status": status,
        "bid_amount": OMIT,
        "bid_strategy": bid_strategy or OMIT,
        "bid_constraints": bid_constraints or OMIT,
        "promoted_object": promoted_object or OMIT,
        # Blank text is left out, as before; a number is sent as given, so end_time 0 (no end) is kept.
        "start_time": OMIT if start_time is None or start_time == "" else start_time,
        "end_time": OMIT if end_time is None or end_time == "" else end_time,
        "daily_budget": OMIT,
        "lifetime_budget": OMIT,
    }
    # New named fields join the payload only when given, so a call that puts
    # them in params (as callers did before they existed) is sent unchanged.
    for key, value in (
        *named_other.items(),
        *named_spend.items(),
        ("dsa_beneficiary", dsa_beneficiary),
        ("dsa_payor", dsa_payor),
        ("adlabels", adlabels),
        *named_delivery.items(),
        *named_later.items(),
    ):
        if value is not None:
            payload[key] = value
    add_validate_only(payload, validate_only=validate_only)
    merge_graph_payload(payload, params)
    client = get_graph_api_client()
    account_id = normalize_account_id(account_id)
    currency = None
    if (
        any(value is not None for value in (bid_amount, daily_budget, lifetime_budget, *named_spend.values()))
        or budget_schedule_needs_currency(schedule)
    ):
        currency = await resolve_account_currency(client, account_id)
    if schedule is not None:
        payload["budget_schedule_specs"] = encode_budget_schedule_specs(schedule, currency)
    if bid_amount is not None:
        payload["bid_amount"] = to_minor_units(
            bid_amount,
            currency,
            field_name="bid_amount",
        )
    _encode_budget_field(payload, "daily_budget", daily_budget, currency=currency)
    _encode_budget_field(payload, "lifetime_budget", lifetime_budget, currency=currency)
    for field_name, value in named_spend.items():
        if value is not None:
            payload[field_name] = to_minor_units(
                value, currency, field_name=field_name, allow_zero=field_name in _ADSET_MIN_SPEND_FIELDS
            )
    data = merge_graph_payload(payload, params)
    try:
        result = await client.create_edge_object(account_id, "adsets", data=data)
    except MetaApiError as error:
        # Meta's own type, code, subcode and text are kept; the hint is added to its message.
        if error.subcode in _MISSING_BID_SUBCODES and "bid_strategy" not in data:
            error.message = f"{error.message} {_NO_BID_STRATEGY_HINT}"
        raise
    response = creation_response(
        action="create_ad_set",
        target={"account_id": account_id, "campaign_id": campaign_id},
        result=result,
        validate_only=validate_only,
    )
    zoneless = [key for key, value in (("start_time", start_time), ("end_time", end_time)) if _time_without_zone(value)]
    if zoneless:
        await _add_zoneless_time_warning(
            response, client, zoneless, result, validate_only=validate_only, known=(account_id, campaign_id)
        )
    return response


# Live, 2026-11-13: an ad set sent with no bid strategy, under a campaign with no
# campaign bid strategy, is refused with subcode 2490487, whose text asks for a bid
# cap. What was missing was the bid strategy.
_MISSING_BID_SUBCODES = (2490487, "2490487")
_NO_BID_STRATEGY_HINT = (
    "No bid strategy was sent with this ad set. For automatic bidding with no cap, pass "
    'bid_strategy="LOWEST_COST_WITHOUT_CAP", or give the campaign a campaign-level bid strategy.'
)


async def _add_zoneless_time_warning(
    response: dict[str, Any],
    client: Any,
    zoneless: list[str],
    result: Any,
    *,
    validate_only: bool,
    known: tuple[Any, ...] = (),
) -> None:
    """Warn that a schedule time had no time zone and, after a real create, show what Meta stored.

    The ad set already exists here, so nothing in this function may raise: a
    failed read-back only changes the warning's wording. Only the new ad set's own id is read
    back (new_object_id): a value that is not an id, or an id in known (the account, the
    campaign), is not read, and the warning says the time could not be read back.
    """
    names = " and ".join(zoneless)
    verb, pronoun = ("was", "it") if len(zoneless) == 1 else ("were", "them")
    warning = (
        f"{names} {verb} given without a time zone, so Meta chose how to read {pronoun}. "
        "To be unambiguous, include a UTC offset, for example 2026-11-27T00:00:00-05:00."
    )
    if not validate_only:
        new_id = new_object_id(result.get("id"), known=known) if isinstance(result, dict) else None
        stored = None
        if new_id is not None:
            try:
                stored = await client.get_object(new_id, fields=["start_time", "end_time"])
            except Exception:  # The create succeeded; a failed read-back must not turn it into an error.
                stored = None
            # An answer about a different ad set does not say what the new one holds: not read back.
            if names_other_object(new_id, stored):
                stored = None
        if isinstance(stored, dict):
            response["stored_schedule"] = {"start_time": stored.get("start_time"), "end_time": stored.get("end_time")}
            warning += " stored_schedule shows the times Meta stored; check they are what you meant."
        else:
            warning += " The time Meta stored could not be read back; check it with get_adset."
    response["warnings"] = [warning]


_ADSET_MONEY_FIELD_TOOLS = {
    "daily_budget": "update_adset_budget",
    "lifetime_budget": "update_adset_budget",
    "bid_amount": "update_adset_bid_amount",
    "bid_info": "update_adset_bid_amount",
    "bid_strategy": "update_adset_bid_strategy",
    "bid_constraints": "update_adset_bid_strategy",
}
# Ad set spend caps and minimum spend targets: Meta stores them in the account
# currency's minor units, like budgets. update_adset takes them as named
# parameters in major units; inside params they would bypass that conversion.
_ADSET_SPEND_FIELDS = (
    "daily_spend_cap",
    "lifetime_spend_cap",
    "daily_min_spend_target",
    "lifetime_min_spend_target",
)
# Meta's Advantage campaign budget guide (ad set-level controls): "To remove
# daily_min_spend_target from an ad set, set it to 0", and the same for the lifetime
# target. Zero is allowed for these two only; spend caps, budgets and bids stay positive.
_ADSET_MIN_SPEND_FIELDS = ("daily_min_spend_target", "lifetime_min_spend_target")
_ADSET_UNSUPPORTED_MONEY_PARAMS = {
    "budget_schedule_specs": (
        "budget_schedule_specs carries budget amounts in minor units and is not supported by update_adset."
    ),
}
_UPDATABLE_ADSET_STATUSES = {"ACTIVE", "PAUSED", "ARCHIVED"}
_OMITTED_PREVIOUS = "Meta returned no value for it; it may not have been set."
_UNREAD_ADSET_PREVIOUS = "Not a field this server reads back from an ad set."
_ADSET_TIME_FORMAT = "an ISO 8601 time with a UTC offset (2026-12-01T00:00:00-05:00) or Unix seconds"


def _parse_iso_time(text: str) -> datetime | None:
    """Parse an ISO 8601 time the way every schedule check in this module does; None when it is not one."""
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _time_without_zone(value: Any) -> bool:
    """True for an ISO 8601 time with no UTC offset; Unix seconds, blanks and unparsable text are not flagged."""
    if not isinstance(value, str) or not value.strip() or value.strip().isdigit():
        return False
    parsed = _parse_iso_time(value.strip())
    return parsed is not None and parsed.tzinfo is None


def _validate_adset_time(value: str | int | None, field_name: str) -> datetime | None:
    """Check an ad set schedule time; None when absent or end_time 0 (Meta's no-end-date value).

    Whole Unix seconds may be a number or digit text; true and false are refused.
    """
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        if value < 0:
            raise ValidationError(f"{field_name} must be a positive Unix time.")
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field_name} must be {_ADSET_TIME_FORMAT}.")
    text = value.strip()
    if text.isdigit():
        seconds = int(text)
        if seconds == 0 and field_name == "end_time":
            return None
        if seconds == 0:
            raise ValidationError(f"{field_name} must be a positive Unix time.")
        return datetime.fromtimestamp(seconds, timezone.utc)
    parsed = _parse_iso_time(text)
    if parsed is None:
        raise ValidationError(f"{field_name} must be {_ADSET_TIME_FORMAT}.")
    if parsed.tzinfo is None:
        raise ValidationError(
            f"{field_name} needs a UTC offset or Z (for example 2026-12-01T00:00:00-05:00) "
            "so the schedule does not shift by the account's time zone."
        )
    return parsed


def validate_schedule_time(value: str | int | None, field_name: str) -> datetime | None:
    """Check a schedule time for another tool module: ISO 8601 with a UTC offset, or Unix seconds."""
    return _validate_adset_time(value, field_name)


def params_half_of_time_pair(named_half: Any, params: dict[str, Any] | None, key: str) -> datetime | None:
    """Read the other half of a start and end pair from params when the caller named only one half.

    The params value is checked by the same rule as the named one, so the pair can be
    compared as it will be sent. None when no half is named or params does not hold
    this one: a call with both halves inside params is not checked.
    """
    if named_half is None or not params or key not in params:
        return None
    value = params[key]
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValidationError(f"{key} inside params must be {_ADSET_TIME_FORMAT}.")
    return _validate_adset_time(value, f"{key} inside params")


def _stored_adset_time(value: Any) -> datetime | None:
    """Read a stored ad set time such as 2026-12-01T00:00:00+0000; None when absent or unreadable."""
    if not isinstance(value, str) or not value.strip():
        return None
    parsed = _parse_iso_time(value.strip())
    return parsed if parsed is not None and parsed.tzinfo is not None else None


@mcp_server.tool()
async def update_adset(
    adset_id: str,
    name: str | None = None,
    targeting: dict[str, Any] | None = None,
    start_time: ScheduleTime | None = None,
    end_time: ScheduleTime | None = None,
    optimization_goal: str | None = None,
    billing_event: str | None = None,
    promoted_object: dict[str, Any] | None = None,
    status: str | None = None,
    validate_only: bool = False,
    params: dict[str, Any] | None = None,
    daily_spend_cap: StrictCurrencyAmount | None = None,
    lifetime_spend_cap: StrictCurrencyAmount | None = None,
    daily_min_spend_target: StrictCurrencyAmount | None = None,
    lifetime_min_spend_target: StrictCurrencyAmount | None = None,
    adlabels: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Edit an ad set's name, targeting, schedule, optimization goal, billing event, promoted object, status, spend caps, minimum spend targets or labels, with before/after. Spend caps and minimum spend targets are in major units of the account currency (12.50 means 12.50, not cents); a minimum spend target of 0 removes it. start_time and end_time take an ISO 8601 time with a UTC offset or whole Unix seconds (a number or digits; end_time 0 means no end); Meta applies daily ones only under a daily campaign budget and lifetime ones under a lifetime campaign budget. status ARCHIVED stops delivery for good: an archived ad set cannot be restored to active from this server. Budgets and bids are rejected here: use update_adset_budget, update_adset_bid_amount or update_adset_bid_strategy. Spend caps and minimum spend targets are refused inside params; use the named parameters. targeting replaces the whole spec. adlabels (a list of {"name": ...} or {"id": ...}) replaces the ad set's whole label set, so include any label to keep; an empty list removes every label. A changed field whose prior value Meta did not return is named in previous_unavailable."""
    adset_id = blank_to_none(adset_id)
    if adset_id is None:
        raise ValidationError("adset_id is required.")
    reject_named_and_params({"adlabels": adlabels}, params)
    if adlabels is not None:
        validate_adlabels(adlabels)
    for field_name, tool_name in _ADSET_MONEY_FIELD_TOOLS.items():
        if params and field_name in params:
            raise ValidationError(f"{field_name} cannot be changed with update_adset; use {tool_name}.")
    reject_money_in_params(params, _ADSET_SPEND_FIELDS)
    for field_name, message in _ADSET_UNSUPPORTED_MONEY_PARAMS.items():
        if params and field_name in params:
            raise ValidationError(message)
    spend = {
        "daily_spend_cap": daily_spend_cap,
        "lifetime_spend_cap": lifetime_spend_cap,
        "daily_min_spend_target": daily_min_spend_target,
        "lifetime_min_spend_target": lifetime_min_spend_target,
    }
    spend = {key: value for key, value in spend.items() if value is not None}
    for field_name, value in spend.items():
        validate_positive_amount(value, field_name=field_name, allow_zero=field_name in _ADSET_MIN_SPEND_FIELDS)
    if status is not None and status not in _UPDATABLE_ADSET_STATUSES:
        raise ValidationError(
            f"status must be one of {sorted(_UPDATABLE_ADSET_STATUSES)}; delete with delete_adset."
        )
    if targeting is not None:
        validate_targeting_placements(targeting)
    new_start = _validate_adset_time(start_time, "start_time")
    new_end = _validate_adset_time(end_time, "end_time")
    if new_start is not None and new_end is not None and new_end <= new_start:
        raise ValidationError("end_time must be after start_time.")
    typed = {
        "name": name,
        "targeting": targeting,
        "start_time": start_time,
        "end_time": end_time,
        "optimization_goal": optimization_goal,
        "billing_event": billing_event,
        "promoted_object": promoted_object,
        "status": status,
        **{field_name: spend.get(field_name) for field_name in _ADSET_SPEND_FIELDS},
    }
    payload: dict[str, Any] = {key: OMIT if value is None else value for key, value in typed.items()}
    # adlabels joins the payload only when given, so a params-only call is sent unchanged.
    if adlabels is not None:
        payload["adlabels"] = adlabels
    add_validate_only(payload, validate_only=validate_only)
    payload = merge_graph_payload(payload, params)
    changes = {key: value for key, value in payload.items() if key != "execution_options"}
    if not changes:
        raise ValidationError("At least one field must be provided for update_adset.")
    readable = FIELD_REFERENCE["adset"]
    read_fields = [key for key in changes if key in readable]
    not_read = [key for key in changes if key not in readable]
    # A one-sided schedule edit is checked against the stored other bound.
    other_bound = None
    if new_start is not None and end_time is None:
        other_bound = "end_time"
    elif new_end is not None and start_time is None:
        other_bound = "start_time"
    bound_reads = [other_bound] if other_bound and other_bound not in read_fields else []
    account_read = ["account_id"] if spend else []
    client = get_graph_api_client()
    previous = await client.get_object(adset_id, fields=["id", *read_fields, *bound_reads, *account_read])
    # The read decides the write when it supplies the account currency or the stored other bound;
    # when it only supplies previous, it is shown as read.
    if spend or other_bound:
        refuse_read_about_other_object(
            adset_id, previous, read="ad set",
            needed_for="its account currency or stored schedule",
        )
    currency = await resolve_account_currency(client, previous.get("account_id")) if spend else None
    for field_name, value in spend.items():
        payload[field_name] = to_minor_units(
            value, currency, field_name=field_name, allow_zero=field_name in _ADSET_MIN_SPEND_FIELDS
        )
    previous_values = {key: previous[key] for key in read_fields if key in previous}
    for field_name in _ADSET_SPEND_FIELDS:
        if field_name in previous_values:
            previous_values[field_name] = from_minor_units(
                previous_values[field_name], currency, field_name=field_name
            )
    incomplete: dict[str, str] = {}
    if "adlabels" in previous_values:
        previous_values["adlabels"], note = read_adlabels(previous_values["adlabels"])
        if note:
            incomplete["adlabels"] = note
    unavailable = {key: _OMITTED_PREVIOUS for key in read_fields if key not in previous}
    unavailable.update({key: _UNREAD_ADSET_PREVIOUS for key in not_read})
    stored = _stored_adset_time(previous.get(other_bound)) if other_bound else None
    if stored is not None and other_bound == "end_time" and new_start is not None and new_start >= stored:
        raise ValidationError(
            f"start_time must be before the ad set's stored end_time {previous.get('end_time')}; "
            "nothing was changed. Pass a later end_time as well."
        )
    if stored is not None and other_bound == "start_time" and new_end is not None and new_end <= stored:
        raise ValidationError(
            f"end_time must be after the ad set's stored start_time {previous.get('start_time')}; "
            "nothing was changed."
        )
    result = await client.update_object(adset_id, data=payload)
    response = mutation_response(
        action="update_adset",
        target={"adset_id": adset_id},
        previous=previous_values,
        current=changes,
    )
    response.update({
        "validation_only": validate_only,
        "applied": not validate_only,
        "previous_not_read": not_read,
        "result": result,
    })
    if unavailable:
        response["previous_unavailable"] = unavailable
    if incomplete:
        response["previous_incomplete"] = incomplete
    if spend:
        response["money_units"] = f"major units of the ad account currency ({currency})"
    return response


# Meta's copies edge on campaigns, ad sets and ads (POST /{id}/copies).
COPY_STATUS_OPTIONS = ("PAUSED", "ACTIVE", "INHERITED_FROM_SOURCE")
COPY_RENAME_STRATEGIES = ("DEEP_RENAME", "ONLY_TOP_LEVEL_RENAME", "NO_RENAME")
_NEW_COPY_PLACEHOLDER = "<id of the new copy>"


def _required_id(value: str | None, field_name: str) -> str:
    """Check a required object id that must not be blank."""
    text = blank_to_none(value) if isinstance(value, str) else None
    if text is None:
        raise ValidationError(f"{field_name} is required.")
    return text


def build_copy_request(
    *,
    deep_copy: bool | None,
    status_option: str,
    rename_strategy: str | None,
    rename_prefix: str | None,
    rename_suffix: str | None,
    new_name: str | None,
    start_time: ScheduleTime | None = None,
    end_time: ScheduleTime | None = None,
    parent: tuple[str, str | None] | None = None,
) -> dict[str, Any]:
    """Validate copy options and build the body for POST /{id}/copies."""
    if status_option not in COPY_STATUS_OPTIONS:
        raise ValidationError(f"status_option must be one of {list(COPY_STATUS_OPTIONS)}.")
    if rename_strategy is not None and rename_strategy not in COPY_RENAME_STRATEGIES:
        raise ValidationError(f"rename_strategy must be one of {list(COPY_RENAME_STRATEGIES)}.")
    if new_name is not None:
        _nonblank_text(new_name, "new_name")
    new_start = _validate_adset_time(start_time, "start_time")
    new_end = _validate_adset_time(end_time, "end_time")
    if new_start is not None and new_end is not None and new_end <= new_start:
        raise ValidationError("end_time must be after start_time.")
    data: dict[str, Any] = {}
    if deep_copy:
        data["deep_copy"] = True
    data["status_option"] = status_option
    rename_options = {
        key: value
        for key, value in (
            ("rename_strategy", rename_strategy),
            ("rename_prefix", rename_prefix),
            ("rename_suffix", rename_suffix),
        )
        if value is not None
    }
    if rename_options:
        data["rename_options"] = rename_options
    if start_time is not None:
        data["start_time"] = start_time
    if end_time is not None:
        data["end_time"] = end_time
    if parent is not None and parent[1] is not None:
        data[parent[0]] = _required_id(parent[1], parent[0])
    return data


# Meta's copies references (ad-campaign-group/copies, ad-campaign/copies) list each copied object as
# {ad_object_type, source_id, copied_id}, with types campaign, ad_set, ad and unique_adcreative.
_COPY_OBJECT_TYPES = ("campaign", "ad_set", "ad", "unique_adcreative")
_COPY_ANSWER_TYPES = {"campaign": "campaign", "adset": "ad_set", "ad": "ad"}


def _copy_list_contradicts(new_id: str, copied: Any, *, source_id: str, own_type: str) -> bool:
    """True when a readable row of the copied-objects list contradicts new_id as the copy of source_id.

    Three contradictions count: a row of another known type whose copy is new_id, a row of
    this type for source_id whose copy is a different id, and a row of this type whose copy is
    new_id but whose source is a different object. Only explicit rows are compared: a
    missing list, a row that is not an object, an unknown or missing type, or a missing or
    unusual id is not a contradiction.
    """
    if not isinstance(copied, list):
        return False
    for item in copied:
        if not isinstance(item, dict):
            continue
        raw_type = item.get("ad_object_type")
        row_type = raw_type.strip().lower() if isinstance(raw_type, str) else None
        if row_type not in _COPY_OBJECT_TYPES:
            continue
        if row_type != own_type and same_object_id(new_id, item.get("copied_id")):
            return True
        if (
            row_type == own_type
            and same_object_id(source_id, item.get("source_id"))
            and names_other_object(new_id, {"id": item.get("copied_id")})
        ):
            return True
        if (
            row_type == own_type
            and same_object_id(new_id, item.get("copied_id"))
            and names_other_object(source_id, {"id": item.get("source_id")})
        ):
            # The list says new_id is the copy of a different object of this type.
            return True
    return False


async def run_copy(
    client_factory: Any,
    *,
    action: str,
    object_type: str,
    source_id: str,
    data: dict[str, Any],
    new_name: str | None,
    dry_run: bool,
) -> dict[str, Any]:
    """Send a copy request (or show it under dry_run), then apply new_name to the copy."""
    id_key = f"{object_type}_id"
    response: dict[str, Any] = {
        "ok": True,
        "action": action,
        "target": {id_key: source_id},
        "dry_run": dry_run,
        "status_option": data["status_option"],
    }
    requests = [{"method": "POST", "path": f"{source_id}/copies", "data": data}]
    if new_name is not None:
        requests.append({"method": "POST", "path": _NEW_COPY_PLACEHOLDER, "data": {"name": new_name}})
    if dry_run:
        response.update({"sent": False, "requests": requests})
        return response
    client = client_factory()
    result = await client.create_edge_object(source_id, "copies", data=data)
    raw_new_id = result.get(f"copied_{object_type}_id") if isinstance(result, dict) else None
    copied = result.get("ad_object_ids") if isinstance(result, dict) else None
    # A copy is a new object. An answer that names, as the copy, an object this call already
    # knows (the source, the campaign or ad set the copy goes into, or an original that the
    # answer itself lists as copied from) does not say which object the copy is, so its id is
    # treated as not returned: nothing later in this call (the rename) is sent to that object.
    # Ids are compared by value (new_object_id), so " 123 ", 123 and "123" are one object. A value
    # that is not an id (true, a negative number, text that is not digits) is not the copy's id either.
    known_objects = [source_id, data.get("campaign_id"), data.get("adset_id")]
    if isinstance(copied, list):
        known_objects.extend(item.get("source_id") for item in copied if isinstance(item, dict))
    returned = raw_new_id not in (None, "") and not (isinstance(raw_new_id, str) and not raw_new_id.strip())
    not_an_id = returned and graph_id_text(raw_new_id) is None
    new_id = new_object_id(raw_new_id, known=known_objects) if returned else None
    named_source = returned and not not_an_id and new_id is None
    # The answer's own list of copied objects can also contradict the copy id: it lists that id as
    # the copy of another type of object, or lists a different copy of the source. Either way the
    # answer does not say which object is the copy, so its id is treated as not returned.
    contradicted = new_id is not None and _copy_list_contradicts(
        new_id, copied, source_id=source_id, own_type=_COPY_ANSWER_TYPES[object_type]
    )
    if contradicted:
        new_id = None
    response.update({
        "sent": True,
        "new_id": new_id,
        "new_ids": {id_key: new_id},
        "copied_objects": [
            {
                "type": item.get("ad_object_type"),
                "source_id": None if item.get("source_id") is None else str(item.get("source_id")),
                "copied_id": None if item.get("copied_id") is None else str(item.get("copied_id")),
            }
            for item in (copied if isinstance(copied, list) else [])
            if isinstance(item, dict)
        ],
        "result": result,
    })
    # copied_objects lists only what could be read; say so rather than let it pass as the full list.
    if isinstance(copied, list):
        unread_copies = sum(1 for item in copied if not isinstance(item, dict))
        if unread_copies:
            response["copied_objects_note"] = (
                f"{unread_copies} of the {len(copied)} copied objects Meta listed could not be read; "
                "copied_objects lists the others only."
            )
    elif copied is not None:
        response["copied_objects_note"] = (
            "Meta listed the copied objects in a shape this server could not read; copied_objects is empty."
        )
    if not_an_id:
        response["warning"] = (
            "Meta's response gave something that is not an id as the new copy's id, so the new copy's id is not "
            "known; find the copy under its parent before acting on it or copying again."
        )
    elif named_source:
        response["warning"] = (
            "Meta's response named an existing object (the source, its parent or a copied original) as the "
            "new copy, so the new copy's id is not known; "
            "find the copy under its parent before acting on it or copying again."
        )
    elif contradicted:
        response["warning"] = (
            "Meta's response disagrees with itself about which object is the copy: its list of copied objects "
            "names the returned id as a different object, or names a different copy of the source. The new "
            "copy's id is not known; find the copy under its parent before acting on it or copying again."
        )
    elif new_id is None:
        response["warning"] = (
            "Meta's response did not include the new copy's id; find the copy under its parent "
            "before acting on it."
        )
    if new_name is None:
        return response
    rename: dict[str, Any] = {"requested": new_name, "applied": False}
    if new_id is None:
        rename["reason"] = "The copy's id is unknown, so it was not renamed."
    else:
        unknown = False
        try:
            await client.update_object(new_id, data={"name": new_name})
        except MetaAdsError as exc:
            # A caught error kept in the result goes through the one helper that cleans such text;
            # a copy call holds no secret of its own.
            unknown = getattr(exc, "mutation_outcome_unknown", False) is True
            rename["error"] = NO_SECRETS.public_error(exc)
        except Exception as exc:  # The copy exists; keep its id in the answer whatever the rename did.
            # The request may have reached Meta before this failed, so the name is not known.
            unknown = True
            rename["error"] = {"type": type(exc).__name__}
        else:
            rename["applied"] = True
        if unknown:
            rename["outcome_unknown"] = True
            rename["next_step"] = (
                f"The copy {new_id} exists, but whether it was renamed is not known; read its name, and "
                f"rename it with update_{object_type} if it still has Meta's default name."
            )
        elif not rename["applied"]:
            rename["next_step"] = (
                f"The copy {new_id} exists with Meta's default name; rename it with update_{object_type}."
            )
    response["rename"] = rename
    return response


@mcp_server.tool()
async def duplicate_campaign(
    campaign_id: GraphId,
    deep_copy: bool = False,
    status_option: str = "PAUSED",
    new_name: str | None = None,
    rename_strategy: str | None = None,
    rename_prefix: str | None = None,
    rename_suffix: str | None = None,
    start_time: ScheduleTime | None = None,
    end_time: ScheduleTime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Copy a campaign with Meta's copy endpoint and return the new ids. The copy is PAUSED unless status_option is ACTIVE or INHERITED_FROM_SOURCE. deep_copy also copies its ad sets and ads; Meta allows at most 3 ads in total for a deep copy made this way. start_time and end_time (deep copy only) set the copied ad sets' schedule. new_name renames the copy after it is made; rename_strategy (DEEP_RENAME, ONLY_TOP_LEVEL_RENAME, NO_RENAME), rename_prefix and rename_suffix control Meta's renaming, which by default appends " - Copy". dry_run returns the exact requests and sends nothing."""
    source_id = _required_id(campaign_id, "campaign_id")
    if not deep_copy and (start_time is not None or end_time is not None):
        raise ValidationError("start_time and end_time apply to a campaign copy only with deep_copy=true.")
    data = build_copy_request(
        deep_copy=deep_copy, status_option=status_option, rename_strategy=rename_strategy,
        rename_prefix=rename_prefix, rename_suffix=rename_suffix, new_name=new_name,
        start_time=start_time, end_time=end_time,
    )
    return await run_copy(
        get_graph_api_client, action="duplicate_campaign", object_type="campaign",
        source_id=source_id, data=data, new_name=new_name, dry_run=dry_run,
    )


@mcp_server.tool()
async def duplicate_adset(
    adset_id: GraphId,
    campaign_id: GraphId | None = None,
    deep_copy: bool = False,
    status_option: str = "PAUSED",
    new_name: str | None = None,
    rename_strategy: str | None = None,
    rename_prefix: str | None = None,
    rename_suffix: str | None = None,
    start_time: ScheduleTime | None = None,
    end_time: ScheduleTime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Copy an ad set with Meta's copy endpoint and return the new ids. The copy is PAUSED unless status_option is ACTIVE or INHERITED_FROM_SOURCE. campaign_id puts the copy under another campaign, whose settings such as budget it then follows; omitted, it stays in the original campaign. deep_copy also copies its ads; Meta allows at most 3 ads for a deep copy made this way. start_time and end_time (ISO 8601 with a UTC offset, or Unix seconds; end_time 0 means no end) override the copied schedule. new_name renames the copy after it is made; rename_strategy, rename_prefix and rename_suffix control Meta's renaming. dry_run returns the exact requests and sends nothing."""
    source_id = _required_id(adset_id, "adset_id")
    data = build_copy_request(
        deep_copy=deep_copy, status_option=status_option, rename_strategy=rename_strategy,
        rename_prefix=rename_prefix, rename_suffix=rename_suffix, new_name=new_name,
        start_time=start_time, end_time=end_time, parent=("campaign_id", campaign_id),
    )
    return await run_copy(
        get_graph_api_client, action="duplicate_adset", object_type="adset",
        source_id=source_id, data=data, new_name=new_name, dry_run=dry_run,
    )
