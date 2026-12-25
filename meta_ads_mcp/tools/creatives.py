"""Creative and experiment tools."""

from __future__ import annotations

import functools
import inspect
import json
import os
import re
import unicodedata
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, TypeAlias
from pydantic import BeforeValidator

from meta_ads_mcp.config import get_settings
from meta_ads_mcp.coordinator import mcp_server
from meta_ads_mcp.errors import MetaAdsError, MetaApiError, RateLimitError, UnsupportedFeatureError, ValidationError
from meta_ads_mcp.graph_api import get_graph_api_client, normalize_account_id
from meta_ads_mcp.graph_payload import OMIT, merge_graph_payload
from meta_ads_mcp.local_files import LocalUpload, open_upload_file, read_upload_file
from meta_ads_mcp.money import (
    CREATIVE_TEST_BUDGET_UNITS,
    resolve_account_currency,
    to_minor_units,
    validate_positive_amount,
)
from meta_ads_mcp.normalize import (
    blank_to_none,
    names_other_object,
    new_object_id,
    normalize_collection,
    read_collection_page,
    refuse_read_about_other_object,
    same_object_id,
)
from meta_ads_mcp.rehearsal import attach, rehearsable, rehearsing
from meta_ads_mcp.schemas import creation_response, mutation_response
from meta_ads_mcp.secret_scrub import ANYWHERE, SecretScrubber, distinct_key
from meta_ads_mcp.tool_types import (
    AccountId,
    FieldList,
    GraphId,
    NonBoolFloat,
    StrictCurrencyAmount,
    StringList,
    coerce_csv_string_list,
)
from meta_ads_mcp.url_secrets import refuse_url_credentials, refuse_url_login_in_text


def _refuse_true_false(value: Any) -> Any:
    """MCP clients may send true or false where a number belongs; never read them as 1 or 0."""
    if isinstance(value, bool):
        raise ValueError("must be a whole number, not true or false")
    return value


# A whole number that refuses true and false (which the lax int type reads as 1 and 0).
_WholeNumber: TypeAlias = Annotated[int, BeforeValidator(_refuse_true_false)]
# A time as ISO 8601 text with a UTC offset, or Unix seconds as a number or digits.
_TimeInput: TypeAlias = Annotated[str | int, BeforeValidator(_refuse_true_false)]

CREATIVE_FIELDS = [
    "id",
    "name",
    "title",
    "body",
    "status",
    "object_story_spec",
    "asset_feed_spec",
    "degrees_of_freedom_spec",
    "url_tags",
    "image_hash",
    "thumbnail_url",
]


# The creative fields that hold a creator's Partnership Ad code (branded_content
# instagram_boost_post_access_token and facebook_boost_post_access_token, from Meta's Instagram and
# Facebook Partnership Ads guides). The one list every tool in this package uses to hide those codes.
PARTNERSHIP_CODE_FIELDS = frozenset({"instagram_boost_post_access_token", "facebook_boost_post_access_token"})
PARTNERSHIP_CODE_SHOWN = "<partnership_ad_code>"
# How deep a raw creative input is searched for codes, so a cyclic or absurdly nested value cannot stall a call.
_CODE_SEARCH_DEPTH = 64


def partnership_codes(*raw_inputs: Any) -> list[str]:
    """Every Partnership Ad code in raw creative inputs: the text value of a code field at any depth.

    Dicts and lists are walked, and a text value that is a JSON object or list is decoded and
    walked too, since a caller may pass a spec (or part of one) as JSON text, which Meta reads the same.
    """
    codes: list[str] = []
    pending: list[tuple[Any, int]] = [(value, 0) for value in raw_inputs]
    while pending:
        value, depth = pending.pop()
        if depth > _CODE_SEARCH_DEPTH:
            continue
        if isinstance(value, str):
            text = value.strip()
            if text[:1] in ("{", "["):
                try:
                    pending.append((json.loads(text), depth + 1))
                except (ValueError, RecursionError):
                    # Text nested too deeply to decode raises RecursionError on some Python
                    # versions; it cannot be a spec Meta would read, so it holds no code.
                    pass
        elif isinstance(value, dict):
            for key, item in value.items():
                if key in PARTNERSHIP_CODE_FIELDS and isinstance(item, str):
                    codes.append(item)
                pending.append((item, depth + 1))
        elif isinstance(value, (list, tuple)):
            pending.extend((item, depth + 1) for item in value)
    return list(dict.fromkeys(codes))


FILE_SHOWN = "<file>"


def local_file_forms(file_path: str, *names: str) -> tuple[str, ...]:
    """Every form of a local file a message can repeat: the path as given, trimmed and expanded, and its names."""
    text = file_path if isinstance(file_path, str) else ""
    return (text, text.strip(), str(Path(text.strip()).expanduser()) if text.strip() else "", *names)


class CallSecrets:
    """The secrets and private file names known in one call, and the one place their text is removed.

    Partnership Ad codes (shown as PARTNERSHIP_CODE_SHOWN) and a local file's path and names (shown
    as FILE_SHOWN) are removed by meta_ads_mcp.secret_scrub at any length, written plainly or encoded.
    A tool that is given a secret is decorated with keeps_call_secrets, which builds the call's
    CallSecrets, cleans every error leaving the tool and passes the whole result once through value()
    at the tool's exit. Inside the call, current_call_secrets() returns it: add() registers a secret
    learned during the call (a file's resolved name, a code read from Meta), and failure_text(exc) and
    public_error(exc) clean a caught error's text where it is kept.
    """

    __slots__ = ("_codes", "_files", "_scrubbers", "_frozen")

    def __init__(self, *, codes: Any = (), files: Any = (), frozen: bool = False) -> None:
        self._codes: list[Any] = list(codes)
        self._files: list[Any] = list(files)
        self._frozen = frozen
        self._build()

    def _build(self) -> None:
        self._scrubbers = [
            scrubber for scrubber in (
                SecretScrubber(self._codes, policy=ANYWHERE, shown=PARTNERSHIP_CODE_SHOWN),
                SecretScrubber(self._files, policy=ANYWHERE, shown=FILE_SHOWN),
            ) if scrubber
        ]

    @classmethod
    def for_creative_inputs(cls, *raw_inputs: Any) -> CallSecrets:
        """The Partnership Ad codes found in raw creative inputs (partnership_codes)."""
        return cls(codes=partnership_codes(*raw_inputs))

    @classmethod
    def for_local_file(cls, file_path: str, *names: str) -> CallSecrets:
        """A local file's path, as given and resolved, and the names it was opened and sent under."""
        return cls(files=local_file_forms(file_path, *names))

    def add(self, *, codes: Any = (), files: Any = ()) -> None:
        """Register secrets learned during the call; from here on they are removed too."""
        if self._frozen:
            raise RuntimeError("NO_SECRETS is shared and takes no secrets; use the call's own CallSecrets.")
        self._codes.extend(codes)
        self._files.extend(files)
        self._build()

    def __enter__(self) -> CallSecrets:
        return self

    def __exit__(self, exc_type: Any, exc: BaseException | None, traceback: Any) -> bool:
        if exc is not None:
            self.scrub(exc)
        return False

    def scrub(self, exc: BaseException) -> None:
        """Clean a raised error and every error behind it, in place."""
        for scrubber in self._scrubbers:
            scrubber.exception(exc)

    def text(self, text: str) -> str:
        for scrubber in self._scrubbers:
            text = scrubber.text(text)
        return text

    def value(self, value: Any, keep: Iterable[tuple[str, ...]] = ()) -> Any:
        """A cleaned copy of a result (any nested value), leaving only the places in keep as they are.

        A path in keep names keys from the top (``"*"`` matches any key or list position); its value is
        kept as it is. A path ending in ``"*keys"`` keeps that mapping's keys and cleans its values.
        These are the places that show the caller's own choice on purpose, such as the name a file
        was sent under.
        """
        paths = [tuple(path) for path in keep]
        if not self._scrubbers:
            return value
        return self._clean(value, paths) if paths else self._clean_all(value)

    def _clean_all(self, value: Any) -> Any:
        for scrubber in self._scrubbers:
            value = scrubber.value(value)
        return value

    def _clean(self, value: Any, paths: list[tuple[str, ...]]) -> Any:
        if any(not path for path in paths):
            return value
        if isinstance(value, dict):
            keys_kept = any(path == ("*keys",) for path in paths)
            shown: dict[Any, Any] = {}
            for key, item in value.items():
                below = [path[1:] for path in paths if path[0] in ("*", key)]
                shown_key = key if keys_kept else self._clean_all(key)
                shown[distinct_key(shown, shown_key)] = self._clean(item, below) if below else self._clean_all(item)
            return shown
        if isinstance(value, list):
            below = [path[1:] for path in paths if path[0] == "*"]
            return [self._clean(item, below) if below else self._clean_all(item) for item in value]
        return self._clean_all(value)

    def failure_text(self, exc: BaseException) -> str:
        """A caught error's text, cleaned, for a result."""
        self.scrub(exc)
        return _failure_reason(exc)

    def public_error(self, exc: BaseException) -> dict[str, Any]:
        """A caught error's public fields (to_public_dict when it has one), cleaned, for a result."""
        self.scrub(exc)
        public = getattr(exc, "to_public_dict", None)
        return public() if callable(public) else {"type": type(exc).__name__}


# A call that knows no secret (the duplicate tools): its caught error text still goes through the same helper.
NO_SECRETS = CallSecrets(frozen=True)

_CURRENT_CALL_SECRETS: ContextVar[CallSecrets | None] = ContextVar("current_call_secrets", default=None)


def current_call_secrets() -> CallSecrets:
    """The CallSecrets of the keeps_call_secrets tool running now."""
    secrets = _CURRENT_CALL_SECRETS.get()
    if secrets is None:
        raise RuntimeError("current_call_secrets() is only available inside a keeps_call_secrets tool.")
    return secrets


@dataclass(frozen=True, slots=True)
class SecretArguments:
    """Which arguments of a tool carry secrets, and which result places show the caller's choice on purpose."""

    codes: tuple[str, ...] = ()  # arguments that are a Partnership Ad code themselves
    raw_specs: tuple[str, ...] = ()  # raw creative inputs, searched for codes (partnership_codes)
    files: tuple[str, ...] = ()  # local file paths
    keep: tuple[tuple[str, ...], ...] = ()  # result places left as they are (CallSecrets.value)
    reads_codes: bool = False  # the tool reads a creative that can hold a code and adds it with add()


def keeps_call_secrets(arguments: SecretArguments) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """The one exit for a tool that is given a secret, or reads one: errors and the whole result are cleaned.

    The call's CallSecrets is built from the declared arguments before the body runs; an error leaving
    the tool is cleaned in place, and the result is passed once through CallSecrets.value (minus the
    keep places) just before it is returned, so no field, present or added later, can carry a secret
    Meta repeated. tests/test_tools_creatives.py fails for any tool in these modules that takes a
    secret-bearing argument without this decorator.
    """

    def decorate(function: Callable[..., Any]) -> Callable[..., Any]:
        signature = inspect.signature(function)

        @functools.wraps(function)
        async def tool(*args: Any, **kwargs: Any) -> Any:
            bound = signature.bind_partial(*args, **kwargs)
            given = bound.arguments
            secrets = CallSecrets(
                codes=[given[name] for name in arguments.codes if isinstance(given.get(name), str)]
                + partnership_codes(*(given.get(name) for name in arguments.raw_specs)),
                files=[
                    form for name in arguments.files if isinstance(given.get(name), str)
                    for form in local_file_forms(given[name])
                ],
            )
            token = _CURRENT_CALL_SECRETS.set(secrets)
            try:
                with secrets:
                    result = await function(*args, **kwargs)
                    return secrets.value(result, arguments.keep)
            finally:
                _CURRENT_CALL_SECRETS.reset(token)

        tool.__secret_arguments__ = arguments  # type: ignore[attr-defined]
        return tool

    return decorate



def _failure_reason(exc: BaseException) -> str:
    """The error text a caller can act on, without assuming an error type."""
    message = getattr(exc, "message", None)
    return str(message if isinstance(message, str) and message else exc) or type(exc).__name__


def is_http_url(value: Any) -> bool:
    """Whether a text starts with http:// or https://, in any letter case (schemes are not case-sensitive)."""
    return isinstance(value, str) and value.strip()[:8].lower().startswith(("http://", "https://"))


def _outcome_unknown(exc: BaseException) -> bool:
    """Whether a failed write may have been carried out.

    True when the error says so, and for any failure that is not one of this server's own
    error types: it may have happened after Meta took the request.
    """
    return bool(getattr(exc, "mutation_outcome_unknown", False)) or not isinstance(exc, MetaAdsError)


def _with_context(exc: Exception, prefix: str) -> Exception:
    """Put what already happened in front of a later failure, whatever its type.

    Meta and rate-limit errors keep their type (and retry guidance); anything else is
    wrapped in a MetaApiError so the message still reaches the caller.
    """
    if isinstance(exc, (MetaApiError, RateLimitError)):
        exc.message = f"{prefix} {exc.message}"
        return exc
    return MetaApiError(message=f"{prefix} {_failure_reason(exc)}", mutation_outcome_unknown=_outcome_unknown(exc))


# The field names a nested boost input can hold, so the only keys an error may name: a call to
# action's own fields (AdCreativeLinkDataCallToAction: type and value) and its value's fields
# (AdCreativeLinkDataCallToActionValue in SDK 26.0.2), and an ad set's promoted_object fields
# (AdPromotedObject in SDK 26.0.2). Any other key may be a misplaced value, such as a token
# pasted as a key, so an error shows it as <key>.
_CALL_TO_ACTION_KEYS = frozenset({"type", "value"})
_CALL_TO_ACTION_VALUE_KEYS = frozenset({
    "android_url", "app_destination", "app_link", "application", "event_id", "ios_url",
    "land_on_whatsapp_catalog", "land_on_whatsapp_profile", "lead_gen_form_id", "link", "link_caption",
    "link_format", "object_store_urls", "page", "product_link", "whatsapp_number",
})
_PROMOTED_OBJECT_KEYS = frozenset({
    "ads_signal_source_type", "application_id", "boosted_product_set_id", "conversion_goal_id",
    "custom_attribution_source_ids", "custom_conversion_id", "custom_event_str", "custom_event_type",
    "dataset_split_id", "dataset_split_ids", "event_id", "full_funnel_objective", "fundraiser_campaign_id",
    "instagram_actor_id", "is_catalog_user_acknowledged", "job_listing_id", "lead_ads_custom_event_str",
    "lead_ads_custom_event_type", "lead_ads_follow_up_event", "lead_ads_form_event_source_type",
    "lead_ads_offsite_conversion_type", "lead_ads_quality_volume_setting", "lead_ads_selected_pixel_id",
    "live_video_destination", "mcme_conversion_id", "multi_event_product", "object_store_url",
    "object_store_urls", "offer_id", "offline_conversion_data_set_id", "offsite_conversion_event_id",
    "omnichannel_object", "page_id", "passback_application_id", "passback_pixel_id", "pixel_aggregation_rule",
    "pixel_id", "pixel_rule", "place_page_set", "place_page_set_id", "product_catalog_id", "product_item_id",
    "product_set", "product_set_id", "product_set_optimization", "retention_days", "smart_pse_enabled",
    "smart_pse_setting", "value_semantic_type", "variation", "whats_app_business_phone_number_id",
    "whatsapp_phone_number",
})
# The keys an error may name at each place, by the path of the mapping that holds them.
_NAMED_KEYS: dict[str, frozenset[str]] = {
    "call_to_action": _CALL_TO_ACTION_KEYS,
    "call_to_action.value": _CALL_TO_ACTION_VALUE_KEYS,
    "promoted_object": _PROMOTED_OBJECT_KEYS,
}


def _key_label(key: Any, known: frozenset[str]) -> str:
    """A nested key as an error may show it: a field name documented at that place, else a placeholder."""
    return key if isinstance(key, str) and key in known else "<key>"


# Bounds for examining a sub-object sent as JSON text: longer text is not decoded, JSON text
# inside JSON text is followed this many levels, and decoded content this many levels deep.
_JSON_TEXT_LIMIT = 100_000
_JSON_TEXT_LEVELS = 3
_JSON_DEPTH_LIMIT = 64


def _json_sub_object(text: str) -> dict[str, Any] | list[Any] | None:
    """The object or list that text encodes as JSON, or None when it is not one (or too long to decode)."""
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[" or len(stripped) > _JSON_TEXT_LIMIT:
        return None
    try:
        decoded = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    return decoded if isinstance(decoded, (dict, list)) else None


def _refuse_url_logins(value: Any, name: str, *, _levels: int = 0, _depth: int = 0) -> None:
    """Refuse a login embedded in any URL inside a nested input, before any request is built.

    Each text value is checked as a URL and scanned for a scheme://login@ anywhere inside
    it (URL parameters, a message), with the scanner the catalog tools use: an @ counts only
    after a scheme:// and before any space, /, ? or #, so an email address, a handle or an
    @ in a path or query is not a login. Text that is a JSON object or list (a sub-object sent encoded) is examined the same
    way, within the bounds above; the value sent on to Meta is not changed. The message
    names a key only when it is a field Meta documents at that place (_NAMED_KEYS); any
    other key, which may be pasted data or a token, as <key>.
    """
    if _levels and _depth > _JSON_DEPTH_LIMIT:
        return
    inside = _depth + 1 if _levels else 0
    if isinstance(value, str):
        decoded = _json_sub_object(value) if _levels < _JSON_TEXT_LEVELS else None
        if decoded is not None:
            _refuse_url_logins(decoded, name, _levels=_levels + 1, _depth=inside)
        elif "@" in value:
            # The whole text as a URL, any scheme://login@ inside it (the catalog tools' scanner),
            # and any //user:password@ inside it at a boundary (this check's opt-in).
            refuse_url_login_in_text(value, name, scheme_relative=True)
    elif isinstance(value, dict):
        known = _NAMED_KEYS.get(name, frozenset())
        for key, item in value.items():
            _refuse_url_logins(item, f"{name}.{_key_label(key, known)}", _levels=_levels, _depth=inside)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _refuse_url_logins(item, f"{name}[{index}]", _levels=_levels, _depth=inside)


def _refuse_payload_url_logins(**payloads: Any) -> None:
    """Refuse a login embedded in any URL of a raw creative payload, named by its parameter."""
    for name, value in payloads.items():
        if value is not None:
            _refuse_url_logins(value, name)


def _ensure_v25_creative_payload(payload: Any) -> None:
    """Reject known deprecated Instagram creative keys for newer API versions."""
    deprecated_keys = {
        "instagram_actor_id": "Use instagram_user_id in object_story_spec instead.",
        "instagram_story_id": "Use instagram_media_id or current Instagram story/media fields instead.",
    }
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in deprecated_keys:
                raise ValidationError(
                    f"{key} is deprecated for newer Marketing API versions. "
                    f"{deprecated_keys[key]}"
                )
            _ensure_v25_creative_payload(value)
    elif isinstance(payload, list):
        for item in payload:
            _ensure_v25_creative_payload(item)


@mcp_server.tool()
async def list_creatives(
    account_id: str,
    limit: int = 50,
    after: str | None = None,
    fields: FieldList | None = None,
) -> dict[str, Any]:
    """Use this when the user needs creative ids or lightweight creative metadata before previewing or creating ads."""
    client = get_graph_api_client()
    params: dict[str, Any] = {"limit": limit}
    if after:
        params["after"] = after
    payload = await client.list_objects(
        normalize_account_id(account_id),
        "adcreatives",
        fields=fields or CREATIVE_FIELDS,
        params=params,
    )
    return normalize_collection(payload)


@mcp_server.tool()
async def get_creative(
    creative_id: str,
    fields: FieldList | None = None,
) -> dict[str, Any]:
    """Get, fetch, look up, show, or inspect what is in one creative by id, including full details for url_tags, asset_feed_spec, object_story_spec, and degrees_of_freedom_spec."""
    creative_id = blank_to_none(creative_id)
    if creative_id is None:
        raise ValidationError("creative_id is required.")
    client = get_graph_api_client()
    creative = await client.get_object(creative_id, fields=fields or CREATIVE_FIELDS)
    return {"item": creative, "summary": {"count": 1}}


@mcp_server.tool()
@keeps_call_secrets(SecretArguments(raw_specs=("object_story_spec", "asset_feed_spec", "degrees_of_freedom_spec", "params")))
@rehearsable
async def create_ad_creative(
    account_id: str,
    name: str,
    object_story_spec: dict[str, Any] | None = None,
    asset_feed_spec: dict[str, Any] | None = None,
    title: str | None = None,
    body: str | None = None,
    image_hash: str | None = None,
    degrees_of_freedom_spec: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Build a reusable creative, including a replacement with an edited asset_feed_spec and preserved placement customization rules; attach it to an existing ad with update_ad_creative. dry_run returns what would be sent and sends nothing."""
    _refuse_payload_url_logins(
        object_story_spec=object_story_spec, asset_feed_spec=asset_feed_spec,
        degrees_of_freedom_spec=degrees_of_freedom_spec, params=params,
    )
    if object_story_spec:
        _ensure_v25_creative_payload(object_story_spec)
    if asset_feed_spec:
        _ensure_v25_creative_payload(asset_feed_spec)
    payload: dict[str, Any] = {
        "name": name,
        "object_story_spec": object_story_spec or OMIT,
        "asset_feed_spec": asset_feed_spec or OMIT,
        "title": title or OMIT,
        "body": body or OMIT,
        "image_hash": image_hash or OMIT,
        "degrees_of_freedom_spec": degrees_of_freedom_spec or OMIT,
    }
    client = get_graph_api_client()
    created = await client.create_edge_object(
        normalize_account_id(account_id),
        "adcreatives",
        data=merge_graph_payload(payload, params),
    )
    response = {
        "ok": True,
        "action": "create_ad_creative",
        "target": {"account_id": normalize_account_id(account_id)},
        "created": created,
    }
    # A new creative's id is an id and not the account's (created_id); an answer that gives something
    # else is not shown as the created creative. An answer with no id is shown as before.
    if not created_id_missing(created) and created_id(created, known=(normalize_account_id(account_id),)) is None:
        response.update({
            "created": None,
            "created_id_unresolved": True,
            "unresolved_result": created,
            "warning": (
                "Meta accepted the request, but its answer did not give a usable id for the new creative (it was "
                "not an id, or it was the account's id). The creative may have been created; look for it before "
                "sending the request again."
            ),
        })
    return response


@mcp_server.tool()
@rehearsable
async def update_ad_creative(ad_id: str, creative_id: str, dry_run: bool = False) -> dict[str, Any]:
    """Replace the creative attached to an existing ad with a prepared creative_id. For placement image changes, inspect get_creative, upload_creative_asset, and create_ad_creative with the edited asset_feed_spec first, then verify the ad with get_ad. dry_run returns what would be sent and sends nothing."""
    ad_id = blank_to_none(ad_id)
    creative_id = blank_to_none(creative_id)
    if ad_id is None or creative_id is None:
        raise ValidationError("ad_id and creative_id are required.")
    client = get_graph_api_client()
    previous = await client.get_object(ad_id, fields=["id", "creative"])
    previous_creative = previous.get("creative")
    previous_creative_id = (
        previous_creative.get("id")
        if isinstance(previous_creative, dict)
        else previous_creative
    )
    attach(previous={"creative_id": previous_creative_id})
    await client.update_object(ad_id, data={"creative": {"creative_id": creative_id}})
    return mutation_response(
        action="update_ad_creative",
        target={"ad_id": ad_id},
        previous={"creative_id": previous_creative_id},
        current={"creative_id": creative_id},
    )


MAX_PREVIEW_FORMATS = 10
DEFAULT_PREVIEW_FORMAT = "DESKTOP_FEED_STANDARD"


def _preview_formats(ad_formats: Any, ad_format: str) -> list[str]:
    """Validate the ad_formats list before any preview request."""
    values = coerce_csv_string_list(ad_formats)
    if not isinstance(values, list) or not values or any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValidationError("ad_formats must list nonblank ad format names, for example MOBILE_FEED_STANDARD.")
    if ad_format != DEFAULT_PREVIEW_FORMAT:
        raise ValidationError("Use ad_format for one placement or ad_formats for several, not both.")
    formats = list(dict.fromkeys(value.strip().upper() for value in values))
    if len(formats) > MAX_PREVIEW_FORMATS:
        raise ValidationError(f"ad_formats accepts at most {MAX_PREVIEW_FORMATS} formats per call.")
    return formats


async def _preview_many(
    *,
    ad_id: str | None,
    account_id: str | None,
    creative_id: str | None,
    creative: dict[str, Any] | None,
    formats: list[str],
) -> dict[str, Any]:
    """Request one preview per format, keeping the formats Meta refused.

    A refused format's error is kept as text in the result, so it goes through the call's
    failure_text, which removes the creative's Partnership Ad codes first.
    """
    client = get_graph_api_client()
    hidden = current_call_secrets()
    items: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for position, ad_format in enumerate(formats):
        try:
            preview = await client.preview_ad(
                ad_id=ad_id,
                account_id=account_id,
                creative_id=creative_id,
                creative=creative,
                ad_format=ad_format,
            )
        except MetaApiError as exc:
            failed.append({"ad_format": ad_format, "error": hidden.failure_text(exc), "code": exc.code})
            continue
        except UnsupportedFeatureError as exc:
            failed.append({"ad_format": ad_format, "error": hidden.failure_text(exc), "code": None})
            continue
        except RateLimitError as exc:
            # Keep the previews already rendered; stop asking while Meta is throttling.
            failed.append({
                "ad_format": ad_format, "error": hidden.failure_text(exc), "code": exc.code, "rate_limited": True,
            })
            failed.extend(
                {"ad_format": remaining, "error": "Not requested: Meta rate-limited an earlier format in this call.", "code": None}
                for remaining in formats[position + 1:]
            )
            break
        items.append({"ad_format": ad_format, "preview": preview})
    return {
        "items": items,
        "failed": failed,
        "summary": {
            "count": len(items),
            "requested_formats": formats,
            "failed_count": len(failed),
            "complete": not failed,
        },
    }


@mcp_server.tool()
@keeps_call_secrets(SecretArguments(raw_specs=("creative",)))
async def preview_ad(
    ad_id: str | None = None,
    account_id: str | None = None,
    creative_id: str | None = None,
    creative: dict[str, Any] | None = None,
    ad_format: str = "DESKTOP_FEED_STANDARD",
    ad_formats: StringList | None = None,
) -> dict[str, Any]:
    """Use this when the user wants a rendered preview for an existing ad, creative id, or draft creative payload. account_id is needed only with a creative payload; ad_id and creative_id are previewed directly. ad_formats previews up to 10 placements in one call (one Meta request each) and reports any format Meta refused."""
    if creative:
        _refuse_url_logins(creative, "creative")
        _ensure_v25_creative_payload(creative)
    if not ad_id and not creative_id and not creative:
        raise ValidationError("Provide ad_id, creative_id, or creative.")
    if creative and not account_id and not ad_id:
        raise ValidationError("account_id is required when previewing from a creative payload.")
    if ad_formats is not None:
        formats = _preview_formats(ad_formats, ad_format)
        return await _preview_many(
            ad_id=ad_id,
            account_id=normalize_account_id(account_id) if account_id else None,
            creative_id=creative_id,
            creative=creative,
            formats=formats,
        )
    client = get_graph_api_client()
    result = await client.preview_ad(
        ad_id=ad_id,
        account_id=normalize_account_id(account_id) if account_id else None,
        creative_id=creative_id,
        creative=creative,
        ad_format=ad_format,
    )
    return {"item": result, "summary": {"count": 1}}


# Meta's ad image reference (act_{id}/adimages) names neither file types nor a size
# limit and points to the Ads Guide, whose image placements list "JPG or PNG" with a
# maximum file size of 30MB (facebook.com/business/ads-guide/image/facebook-feed).
IMAGE_FILE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
MAX_IMAGE_BYTES = 30 * 1024 * 1024


def _read_image_file(file_path: str) -> LocalUpload:
    """Read an image from the operator's upload folder; errors never quote the path."""
    return read_upload_file(
        file_path,
        allowed_types=IMAGE_FILE_TYPES,
        max_bytes=MAX_IMAGE_BYTES,
        too_large_hint="Meta's Ads Guide gives 30 MB as the largest image file for ads.",
    )


def _legacy_image_file_name(file_path: str, resolved_name: str) -> str:
    """The multipart file name master sent: the last part of the caller's path.

    master's Graph client sent Path(file_path).name, so an accepted link inside the upload
    folder (hero.jpg pointing to source.png) went up as hero.jpg, and Meta keys its answer
    by that name. Only a single, plain path component is used; anything else (empty, . or
    .., a separator, a control or invisible character) falls back to the real file's name.
    Video uploads send the same name; the file type is still judged from the real file.
    """
    name = Path(file_path.strip()).expanduser().name if isinstance(file_path, str) else ""
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or any(unicodedata.category(character).startswith("C") for character in name)
    ):
        return resolved_name
    return name


# Meta keys its adimages answer by the name the file was sent under, which this tool chose on purpose;
# a rehearsal shows that same name (never the path or the contents) as the file name it would send.
@mcp_server.tool()
@keeps_call_secrets(SecretArguments(files=("file_path",), keep=(
    ("uploaded", "images", "*keys"),
    ("would_send", "files", "*", "file_name"),
)))
@rehearsable
async def upload_creative_asset(
    account_id: str,
    file_path: str | None = None,
    image_url: str | None = None,
    name: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Use this when the user needs an image asset uploaded before creating or updating a creative. Give exactly one of image_url or file_path. file_path is read only from the folder named by the META_UPLOAD_DIR environment variable (a path inside it, or a name relative to it); local files are refused while that variable is unset. Files must be JPG or PNG (.jpg, .jpeg or .png, the types Meta's Ads Guide lists for image ads) and at most 30 MB. dry_run returns what would be sent and sends nothing."""
    if bool(file_path) == bool(image_url):
        raise ValidationError("Provide exactly one of file_path or image_url.")
    if isinstance(image_url, str):
        refuse_url_login_in_text(image_url, "image_url")
    image_file = _read_image_file(file_path) if file_path else None
    client = get_graph_api_client()
    if image_file is not None:
        # Accepted: send the name master's Graph client sent, the last part of the caller's path.
        file_name = _legacy_image_file_name(file_path, image_file.name)
        # A file name can itself be private: no error, log line or answer from Meta names the file.
        current_call_secrets().add(files=local_file_forms(file_path, image_file.name, file_name))
        result = await client.upload_ad_image(
            normalize_account_id(account_id),
            file_name=file_name,
            file_content=image_file.content,
            name=name,
        )
    else:
        result = await client.upload_ad_image(
            normalize_account_id(account_id),
            image_url=image_url,
            name=name,
        )
    return {
        "ok": True,
        "action": "upload_creative_asset",
        "target": {"account_id": normalize_account_id(account_id)},
        "uploaded": result,
    }


MAX_DIRECT_VIDEO_BYTES = 25 * 1024 * 1024
# Meta's Ads Guide gives 4 GB as the largest video file for ads.
MAX_CHUNKED_VIDEO_BYTES = 4_000_000_000
# Meta chooses each chunk's size; this server refuses to hold more than this in memory at once.
MAX_VIDEO_CHUNK_BYTES = 256 * 1024 * 1024
# Separate from the file size: a cap on requests, so a stalled session cannot run forever.
MAX_CHUNKED_TRANSFER_REQUESTS = 10_000
VIDEO_UPLOAD_HOST = "graph-video.facebook.com"
# Container formats Meta lists as supported for ad videos.
VIDEO_FILE_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/x-m4v",
    ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".wmv": "video/x-ms-wmv",
    ".flv": "video/x-flv",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".3gp": "video/3gpp",
    ".gif": "image/gif",
}
VIDEO_STATUS_FIELDS = ["id", "status"]
AD_IMAGE_READ_FIELDS = ["id", "hash", "name", "url", "permalink_url", "width", "height", "status", "created_time"]


def _video_processing_status(video: dict[str, Any]) -> str | None:
    """Return Meta's overall video_status (ready, processing, error, expired) when present."""
    status = video.get("status")
    if isinstance(status, dict) and isinstance(status.get("video_status"), str):
        return status["video_status"]
    return None


@dataclass(slots=True)
class _OpenVideo:
    """A local video opened for upload: the open descriptor is what gets read.

    name is the real file's name (its type was judged from it); sent_name is the name sent
    to Meta and shown in plans and results: the last part of the caller's path, as image
    uploads send it, so an accepted in-folder link hero.mp4 to source.mp4 goes up as hero.mp4.
    """

    descriptor: int
    name: str
    size: int
    modified_ns: int
    sent_name: str


_FILE_CHANGED = (
    "The local file changed while it was being uploaded (its size or modification time is not what it was "
    "when it was opened), so the bytes sent may not be the whole file."
)


def _video_file_change(video: _OpenVideo) -> str | None:
    """Why the opened file no longer matches what was opened, or None when it is unchanged."""
    try:
        details = os.fstat(video.descriptor)
    except OSError:
        return "The local file could not be checked for changes while it was being uploaded."
    if details.st_size != video.size or details.st_mtime_ns != video.modified_ns:
        return _FILE_CHANGED
    return None


def _open_upload_video(file_path: str, parameter: str = "file_path") -> _OpenVideo:
    """Open a video inside the upload folder without reading it all into memory.

    local_files.open_upload_file does every check (folder from META_UPLOAD_DIR, links
    resolved and checked, type from the real name, no link followed on the way to the
    file, size read from the open file). The caller closes the descriptor.
    """
    opened = open_upload_file(
        file_path,
        allowed_types=VIDEO_FILE_TYPES,
        max_bytes=MAX_CHUNKED_VIDEO_BYTES,
        parameter=parameter,
        too_large_message=(
            f"{parameter} is larger than this server's {MAX_CHUNKED_VIDEO_BYTES}-byte limit for "
            "video uploads (Meta's limit for ad videos is 4 GB)."
        ),
    )
    try:
        details = os.fstat(opened.descriptor)
    except OSError:
        os.close(opened.descriptor)
        raise ValidationError(f"{parameter} could not be read.") from None
    if details.st_size != opened.size:
        os.close(opened.descriptor)
        raise ValidationError(f"{parameter} changed size while it was being opened; try again once it is complete.")
    return _OpenVideo(
        descriptor=opened.descriptor, name=opened.name, size=opened.size, modified_ns=details.st_mtime_ns,
        sent_name=_legacy_image_file_name(file_path, opened.name),
    )


def _read_video_bytes(video: _OpenVideo, offset: int, length: int) -> bytes:
    """Read exactly length bytes at offset from the opened file, or refuse."""
    pieces: list[bytes] = []
    remaining = length
    position = offset
    while remaining > 0:
        piece = os.pread(video.descriptor, remaining, position)
        if not piece:
            raise ValidationError("file_path changed size while it was being uploaded.")
        pieces.append(piece)
        remaining -= len(piece)
        position += len(piece)
    return b"".join(pieces)


def _offset(value: Any) -> int | None:
    """Meta returns offsets as numeric strings."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


class _ChunkedUploadStopped(Exception):
    """Meta's chunked-upload answer could not be followed safely."""


async def _chunked_video_upload(
    client: Any,
    account: str,
    video: _OpenVideo,
    meta_fields: dict[str, Any],
) -> dict[str, Any]:
    """Run start, transfer and finish on the advideos edge; on failure name the session and what was sent.

    The upload is complete only when Meta's offsets reach the file size. Each answer must
    continue exactly where the chunk just sent ended: no gap (bytes never sent) and no
    step backwards. The opened file is checked for changes before each transfer and before
    the finish. Messages never name the local file.
    """
    try:
        started = await client.post_ad_video_upload_phase(
            account, data={"upload_phase": "start", "file_size": video.size},
        )
    except Exception as exc:
        prefix = "Starting the chunked upload failed, so nothing was transferred."
        if _outcome_unknown(exc):
            prefix = (
                "Starting the chunked upload may or may not have opened an upload session; "
                "no video bytes were sent."
            )
        wrapped = _with_context(exc, f"{prefix} Reason:")
        if wrapped is exc:
            raise
        raise wrapped from exc
    # The session id is read as text (or a whole number); something else is never turned into text
    # and sent. It names an upload session, not a Graph object, so it is compared with nothing.
    session_id = (_graph_id_text(started.get("upload_session_id")) if isinstance(started, dict) else None) or ""
    # The new video's id (new_object_id): something that is not an id, or the account's own id, is
    # not the new video, so no status is read for it.
    named_video = started.get("video_id") if isinstance(started, dict) else None
    video_id = new_object_id(named_video, known=(account,)) or ""
    video_unusable = not video_id and named_video is not None and not (
        isinstance(named_video, str) and not named_video.strip()
    )
    if not session_id:
        raise MetaApiError(message="Meta did not return an upload session for the chunked upload; nothing was transferred.")
    progress = {"phase": "transfer", "confirmed": 0, "requests": 0}

    def stopped_message(reason: str) -> str:
        message = (
            f"The chunked upload stopped during the {progress['phase']} step: upload session {session_id}, "
            f"video {video_id or ('not known' if video_unusable else 'not returned')}. Meta confirmed {progress['confirmed']} of {video.size} bytes "
            f"({progress['requests']} transfer requests sent)."
        )
        if progress["phase"] == "finish":
            message += (
                " The finish may have been accepted even so; check "
                f"list_ad_videos(video_ids=['{video_id}']) before uploading again."
                if progress.get("unknown")
                else " The session was not finished, so the video is not ready; upload the file again to retry."
            )
        else:
            message += " The session was not finished, so the video is not ready; upload the file again to retry."
        return f"{message} Reason: {reason}"

    try:
        start = _offset(started.get("start_offset"))
        end = _offset(started.get("end_offset"))
        sent_end: int | None = None
        while True:
            if start is None or end is None or not 0 <= start <= end <= video.size:
                raise _ChunkedUploadStopped(
                    f"Meta asked for bytes {started.get('start_offset') if start is None else start} to "
                    f"{started.get('end_offset') if end is None else end}, outside the {video.size}-byte file."
                )
            expected = 0 if sent_end is None else sent_end
            if start < expected:
                raise _ChunkedUploadStopped(
                    f"Meta's next chunk (from byte {start}) did not move forward to byte {expected}, "
                    "where the bytes already sent end."
                )
            if start > expected:
                raise _ChunkedUploadStopped(
                    f"Meta's next chunk starts at byte {start}, but only bytes 0 to {expected} were sent in this "
                    f"session, so bytes {expected} to {start} would never be sent."
                )
            progress["confirmed"] = start
            if start == end:
                if end != video.size:
                    raise _ChunkedUploadStopped(
                        f"Meta ended the transfer at byte {end} of the {video.size}-byte file, so the rest was never sent."
                    )
                break
            if end - start > MAX_VIDEO_CHUNK_BYTES:
                raise _ChunkedUploadStopped(
                    f"Meta asked for a {end - start}-byte chunk, larger than this server reads at once ({MAX_VIDEO_CHUNK_BYTES} bytes)."
                )
            if progress["requests"] >= MAX_CHUNKED_TRANSFER_REQUESTS:
                raise _ChunkedUploadStopped(
                    f"The upload reached this server's {MAX_CHUNKED_TRANSFER_REQUESTS}-request limit for one video."
                )
            changed = _video_file_change(video)
            if changed:
                raise _ChunkedUploadStopped(changed)
            chunk = _read_video_bytes(video, start, end - start)
            progress["requests"] += 1
            answer = await client.post_ad_video_upload_phase(
                account,
                data={"upload_phase": "transfer", "upload_session_id": session_id, "start_offset": start},
                files={"video_file_chunk": (video.sent_name, chunk)},
            )
            sent_end = end
            started = answer if isinstance(answer, dict) else {}
            start = _offset(started.get("start_offset"))
            end = _offset(started.get("end_offset"))
        progress["phase"] = "finish"
        changed = _video_file_change(video)
        if changed:
            raise _ChunkedUploadStopped(changed)
        finished = await client.post_ad_video_upload_phase(
            account, data={"upload_phase": "finish", "upload_session_id": session_id, **meta_fields},
        )
        if not (isinstance(finished, dict) and finished.get("success") is True):
            # The finish was sent. Only an explicit false says it was not made; an answer
            # that says neither leaves the video's state unknown.
            progress["unknown"] = not (isinstance(finished, dict) and finished.get("success") is False)
            raise _ChunkedUploadStopped("Meta did not confirm the finish (no success: true in its answer).")
        # Meta has finished the video; a change while the finish was in flight is reported
        # with the result, never as a failure.
        changed_after = _video_file_change(video)
    except _ChunkedUploadStopped as stop:
        raise MetaApiError(
            message=stopped_message(str(stop)), mutation_outcome_unknown=bool(progress.get("unknown")),
        ) from None
    except ValidationError as exc:
        raise MetaApiError(message=stopped_message(str(exc))) from None
    except Exception as exc:
        meta_error = isinstance(exc, (MetaApiError, RateLimitError))
        # A failure in this server while the finish was in flight may have come after Meta took it.
        progress["unknown"] = _outcome_unknown(exc) or (not meta_error and progress["phase"] == "finish")
        message = stopped_message(_failure_reason(exc))
        if meta_error:
            exc.message = message
            raise
        raise MetaApiError(message=message, mutation_outcome_unknown=bool(progress["unknown"])) from exc
    return {
        "video_id": video_id or None,
        "video_id_unusable": video_unusable,
        "finish": finished,
        "changed_after_send": changed_after,
        "upload": {
            "mode": "chunked",
            "upload_session_id": session_id,
            "file_name": video.sent_name,
            "bytes": video.size,
            "bytes_confirmed": progress["confirmed"],
            "transfer_requests": progress["requests"],
        },
    }


def _chunked_plan(account: str, video: _OpenVideo, meta_fields: dict[str, Any]) -> dict[str, Any]:
    """What a chunked upload sends, for dry_run."""
    path = f"{account}/advideos"
    return {
        "method": "POST",
        "path": path,
        "host": VIDEO_UPLOAD_HOST,
        "upload": "chunked",
        "source": {"file_name": video.sent_name, "bytes": video.size},
        "requests": [
            {"method": "POST", "path": path, "data": {"upload_phase": "start", "file_size": video.size}},
            {
                "method": "POST",
                "path": path,
                "data": {"upload_phase": "transfer", "upload_session_id": "<from start>", "start_offset": "<from Meta>"},
                "files": {"video_file_chunk": "<the bytes from start_offset to end_offset that Meta names>"},
                "repeats": (
                    "while each answer continues exactly where the chunk sent ended, until start_offset and "
                    "end_offset both equal the file size"
                ),
            },
            {"method": "POST", "path": path, "data": {"upload_phase": "finish", "upload_session_id": "<from start>", **meta_fields}},
        ],
    }


async def _read_video_status(client: Any, video_id: str | None, *, unusable: bool = False) -> dict[str, Any]:
    """Read processing status after an upload; a failed read never hides the video id.

    A failed read's text is kept in status_note, so it goes through the call's failure_text, which
    removes the local file's path and names first, as for an error that escapes. unusable: Meta's
    answer named something as the video's id that cannot be the new video (not an id, or the
    account's id), so nothing is read and the note says the video may exist.
    """
    if video_id is None and unusable:
        return {
            "processing_status": None,
            "status": None,
            "status_note": (
                "Meta accepted the upload, but what its answer gave as the video's id is not a usable video id "
                "(something that is not an id, or the account's own id), so the new video's id and status are not "
                "known. The video may have been uploaded; check list_ad_videos before uploading again."
            ),
        }
    if video_id is None:
        return {
            "processing_status": None,
            "status": None,
            "status_note": "Meta returned no video id; check list_ad_videos before uploading again.",
        }
    try:
        video = await client.get_object(video_id, fields=VIDEO_STATUS_FIELDS)
    except Exception as exc:
        return {
            "processing_status": None,
            "status": None,
            "status_note": (
                f"The upload succeeded (video {video_id}) but its status could not be read: {current_call_secrets().failure_text(exc)} "
                "Check list_ad_videos(video_ids=...) before using it."
            ),
        }
    if names_other_object(video_id, video):
        # A status read about another video says nothing about this upload, so "ready" is never claimed from it.
        return {
            "processing_status": None,
            "status": None,
            "status_note": (
                f"The upload succeeded (video {video_id}) but Meta's status read answered about a different video "
                f"({_graph_id_text(video.get('id'))}), so this video's status is not known. "
                "Check list_ad_videos(video_ids=...) before using it."
            ),
        }
    processing_status = _video_processing_status(video)
    if processing_status == "ready":
        note = "Video is ready to use."
    elif processing_status is None:
        # Nothing was read about processing, so nothing is said about it.
        note = (
            f"The upload succeeded (video {video_id}) but Meta's answer did not include its processing status. "
            "Check list_ad_videos(video_ids=...) before using it."
        )
    else:
        note = "Meta is still processing or reported a problem; check list_ad_videos(video_ids=...) before using it."
    return {"processing_status": processing_status, "status": video.get("status"), "status_note": note}


# The name a file is sent under is shown on purpose in upload and in a dry run's plan.
@mcp_server.tool()
@keeps_call_secrets(SecretArguments(files=("file_path",), keep=(
    ("upload", "file_name"), ("would_send", "source", "file_name"), ("would_send", "data", "source", "file_name"),
)))
async def upload_ad_video(
    account_id: AccountId,
    video_url: str | None = None,
    file_path: str | None = None,
    name: str | None = None,
    title: str | None = None,
    description: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Upload a video to the ad account's video library from a public http(s) URL (video_url) or a local file in the upload folder (file_path, up to 4 GB), and return the video id and Meta's processing status. Files above 25 MB go through Meta's chunked upload; if it stops, the error names the upload session and how many bytes Meta confirmed. Meta processes the video after upload; check list_ad_videos(video_ids=...) until processing_status is ready before using it in a creative. dry_run returns what would be sent and sends nothing."""
    account = blank_to_none(account_id)
    if account is None:
        raise ValidationError("account_id is required.")
    url = blank_to_none(video_url)
    path_text = blank_to_none(file_path)
    if bool(url) == bool(path_text):
        raise ValidationError("Provide exactly one of video_url or file_path.")
    title = blank_to_none(title)
    if title is not None and len(title) >= 255:
        raise ValidationError("title must be under 255 characters.")
    if url:
        refuse_url_credentials(url, "video_url")
        if not is_http_url(url):
            raise ValidationError("video_url must be a public http:// or https:// URL.")
    meta_fields = {
        key: value
        for key, value in (("name", blank_to_none(name)), ("title", title), ("description", blank_to_none(description)))
        if value is not None
    }
    resolved_account = normalize_account_id(account)
    target = {"account_id": resolved_account}
    if url:
        return await _upload_video_request(
            resolved_account, target, data={"file_url": url, **meta_fields}, files=None,
            shown={"file_url": url, **meta_fields}, upload={"mode": "url"}, dry_run=dry_run,
        )
    # Only from the operator's upload folder: a path from the model must not be able
    # to send some other file on this machine to Meta.
    video = _open_upload_video(path_text)
    # A file name can itself be private: no error, log line, note or answer from Meta names the file.
    current_call_secrets().add(files=local_file_forms(path_text, video.name, video.sent_name))
    try:
        return await _upload_video_file(resolved_account, target, video, meta_fields, dry_run=dry_run)
    finally:
        os.close(video.descriptor)


async def _upload_video_file(
    account: str,
    target: dict[str, Any],
    video: _OpenVideo,
    meta_fields: dict[str, Any],
    *,
    dry_run: bool,
) -> dict[str, Any]:
    """Upload an opened local video in one request or in chunks; the caller closes it."""
    if video.size <= MAX_DIRECT_VIDEO_BYTES:
        source = {"file_name": video.sent_name, "bytes": video.size}
        content = b""
        if not dry_run:
            content = _read_video_bytes(video, 0, video.size)
            if _video_file_change(video):
                raise ValidationError(
                    "file_path changed while it was being read (its size or modification time differs from when it "
                    "was opened), so nothing was sent. Upload it again once it is complete."
                )
        response = await _upload_video_request(
            account, target, data=dict(meta_fields), files={"source": (video.sent_name, content)},
            shown={"source": source, **meta_fields}, upload={"mode": "direct", **source}, dry_run=dry_run,
        )
        if not dry_run:
            _note_change_after_send(response, _video_file_change(video))
        return response
    if dry_run:
        return {
            "ok": True,
            "action": "upload_ad_video",
            "dry_run": True,
            "sent": False,
            "target": target,
            "would_send": _chunked_plan(account, video, meta_fields),
        }
    client = get_graph_api_client()
    outcome = await _chunked_video_upload(client, account, video, meta_fields)
    response = creation_response(action="upload_ad_video", target=target, result={"finish": outcome["finish"]})
    response.update({"video_id": outcome["video_id"], "upload": outcome["upload"]})
    response.update(await _read_video_status(client, outcome["video_id"], unusable=outcome["video_id_unusable"]))
    # The last await is the status read: check the open file again after it, so a change
    # while it was in flight is reported (as the direct path does). A change already seen
    # right after the finish still counts if this later check cannot be made.
    changes = (outcome["changed_after_send"], _video_file_change(video))
    _note_change_after_send(response, _FILE_CHANGED if _FILE_CHANGED in changes else next((c for c in changes if c), None))
    return response


def _note_change_after_send(response: dict[str, Any], change: str | None) -> None:
    """Keep a finished upload's success, and say plainly when the local file changed after its bytes were sent.

    Meta already has the video, so this is never an error and does not suggest uploading
    again blindly: the caller checks the uploaded video first.
    """
    if change is None:
        return
    video_id = response.get("video_id")
    video = f"video {video_id}" if video_id else "the video"
    check = f"list_ad_videos(video_ids=['{video_id}'])" if video_id else "list_ad_videos"
    if change == _FILE_CHANGED:
        response["file_changed"] = True
        warning = (
            f"The upload finished on Meta's side ({video}), but the local file changed after its last bytes were "
            "sent (its size or modification time differs from when it was opened). The uploaded video may be "
            "missing the end of the file or differ from it now. Check the video with "
            f"{check} and watch it before using it; upload the finished file again only if the video is incomplete."
        )
    else:
        response["file_changed"] = None
        warning = (
            f"The upload finished on Meta's side ({video}), but the local file could not be checked for changes "
            f"after its last bytes were sent. Check the video with {check} and watch it before using it."
        )
    response["warnings"] = [*response.get("warnings", []), warning]
    response["status_note"] = (
        f"Check the video with {check} before using it: the local file may not match what was uploaded (see warnings)."
    )


async def _upload_video_request(
    account: str,
    target: dict[str, Any],
    *,
    data: dict[str, Any],
    files: dict[str, Any] | None,
    shown: dict[str, Any],
    upload: dict[str, Any],
    dry_run: bool,
) -> dict[str, Any]:
    """One-request upload (URL or a small file), then a status read."""
    if dry_run:
        return {
            "ok": True,
            "action": "upload_ad_video",
            "dry_run": True,
            "sent": False,
            "target": target,
            "would_send": {"method": "POST", "path": f"{account}/advideos", "data": shown},
        }
    client = get_graph_api_client()
    uploaded = await client.create_edge_object(account, "advideos", data=data, files=files)
    # The new video's id, under id or, when id is absent, video_id (new_object_id): something that is
    # not an id, or the account's own id, is not the new video, so no status is read for it.
    answer = uploaded if isinstance(uploaded, dict) else {}
    id_key = "id" if not created_id_missing(answer) else "video_id"
    named = answer.get(id_key)
    video_id = new_object_id(named, known=(account,))
    unusable = video_id is None and named is not None and not (isinstance(named, str) and not named.strip())
    response = creation_response(action="upload_ad_video", target=target, result=uploaded)
    response.update({"video_id": video_id, "upload": upload})
    response.update(await _read_video_status(client, video_id, unusable=unusable))
    return response


@mcp_server.tool()
async def delete_ad_image(
    account_id: AccountId,
    image_hash: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Use this only when the user explicitly wants an image removed from the ad account's image library. Reads the image by hash first and returns it as previous; Meta removes it from the account library (its documentation calls this dissociating the image). Nothing is deleted when the hash is not found. dry_run reads the image and sends nothing."""
    account = blank_to_none(account_id)
    image_hash = blank_to_none(image_hash)
    if account is None or image_hash is None:
        raise ValidationError("account_id and image_hash are required.")
    resolved_account = normalize_account_id(account)
    client = get_graph_api_client()
    listing = await client.get_ad_images_by_hashes(resolved_account, hashes=[image_hash], fields=AD_IMAGE_READ_FIELDS)
    rows, unreadable_rows, page_unreadable = read_collection_page(listing)
    matches = [item for item in rows if item.get("hash") == image_hash]
    if not matches and (page_unreadable or unreadable_rows):
        # What could not be read may be the image: "not found" would be a claim the read does not support.
        what = "its answer" if page_unreadable else f"{unreadable_rows} of the entries in its answer"
        raise ValidationError(
            f"Meta's read of the image in {resolved_account} could not be used ({what} could not be read), so it is "
            "not known whether the image exists. Nothing was deleted."
        )
    if not matches:
        raise ValidationError(f"No image with the given image_hash was found in {resolved_account}; nothing was deleted.")
    # Meta's AdImage reference: the hash "uniquely identifies the image", so every match is a copy of one
    # image, and the delete (by hash) is the same whichever copy is shown. Copies that differ are all
    # shown rather than one chosen for previous.
    previous = matches[0]
    copies = [match for index, match in enumerate(matches) if match not in matches[:index]]
    target = {"account_id": resolved_account, "image_hash": image_hash}
    extra: dict[str, Any] = {}
    if len(copies) > 1:
        extra = {
            "previous_copies": copies,
            "previous_note": (
                f"Meta listed {len(copies)} differing entries for this image hash; previous is the first, and "
                "previous_copies lists them all. The delete is by hash, so it is the same for every copy."
            ),
        }
    if dry_run:
        return {
            "ok": True,
            "action": "delete_ad_image",
            "dry_run": True,
            "sent": False,
            "target": target,
            "previous": previous,
            **extra,
            "would_send": {"method": "DELETE", "path": f"{resolved_account}/adimages", "data": {"hash": image_hash}},
        }
    result = await client.delete_edge_object(resolved_account, "adimages", data={"hash": image_hash})
    response = mutation_response(
        action="delete_ad_image",
        target=target,
        previous=previous,
        current={"hash": image_hash, "in_account_library": False},
    )
    response.update(extra)
    response["result"] = result
    return response


@mcp_server.tool()
@rehearsable
async def setup_ab_test(
    owner_id: str,
    name: str,
    description: str | None = None,
    ad_study_type: str = "SPLIT_TEST_V2",
    cell_ids: StringList | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    observation_type: str | None = None,
    confidence_level: NonBoolFloat | None = None,
    hypothesis: str | None = None,
    params: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Use this when the user explicitly wants to create a Meta split test or ad study object. dry_run returns what would be sent and sends nothing."""
    payload: dict[str, Any] = {
        "name": name,
        "type": ad_study_type,
        "description": description or OMIT,
        "cell_ids": cell_ids or OMIT,
        "start_time": start_time or OMIT,
        "end_time": end_time or OMIT,
        "observation_type": observation_type or OMIT,
        "confidence_level": OMIT if confidence_level is None else confidence_level,
        "hypothesis": hypothesis or OMIT,
    }
    client = get_graph_api_client()
    data = merge_graph_payload(payload, params)
    if "daily_budget" in str(data.get("creative_test_config")):
        attach(money_units=CREATIVE_TEST_BUDGET_UNITS)
    created = await client.create_edge_object(owner_id, "ad_studies", data=data)
    response = {
        "ok": True,
        "action": "setup_ab_test",
        "target": {"owner_id": owner_id},
        "created": created,
    }
    # A new study's id is an id and not its owner's (created_id); an answer that gives something else
    # is not shown as the created study. An answer with no id is shown as before.
    if not created_id_missing(created) and created_id(created, known=(owner_id,)) is None:
        response.update({
            "created": None,
            "created_id_unresolved": True,
            "unresolved_result": created,
            "warning": (
                "Meta accepted the request, but its answer did not give a usable id for the new study (it was not "
                "an id, or it was the owner's id). The study may have been created; look for it before sending the "
                "request again."
            ),
        })
    return response


_ADLABEL_OPERATIONS = ("set", "add", "remove")


def _normalize_adlabels(adlabels: Any) -> list[dict[str, str]]:
    """Each label is {"id": digits} or {"name": text}. Errors count list positions from 0, as everywhere else."""
    if not isinstance(adlabels, list):
        raise ValidationError('adlabels must be a list of labels such as [{"name": "spring"}] or [{"id": "123"}].')
    labels: list[dict[str, str]] = []
    for index, label in enumerate(adlabels):
        if not isinstance(label, dict) or set(label) - {"id", "name"} or len(label) != 1:
            raise ValidationError(f"adlabels[{index}] must have exactly one of id or name.")
        key, value = next(iter(label.items()))
        text = blank_to_none(value) if isinstance(value, str) else None
        if text is None or (key == "id" and not text.isdigit()):
            expected = "a numeric label id" if key == "id" else "nonblank"
            raise ValidationError(f"adlabels[{index}] {key} must be {expected}.")
        labels.append({key: text})
    return labels


def _label_matches(existing: dict[str, Any], wanted: dict[str, str]) -> bool:
    key, value = next(iter(wanted.items()))
    return str(existing.get(key) or "") == value


# One nested page of labels, read with the creative. AdCreative has no readable
# adlabels edge to page through, so a creative with more labels than this cannot be
# read completely, and a removal (which sends the full replacement set) is refused.
ADLABEL_READ_LIMIT = 100
ADLABEL_READ_FIELD = f"adlabels.limit({ADLABEL_READ_LIMIT}){{id,name}}"
_MORE_LABELS_THAN_ONE_READ = f"the creative has more labels than one read returns ({ADLABEL_READ_LIMIT})"


def label_identity(label: Any) -> dict[str, str] | None:
    """How a label read from Meta is sent back: {"id": ...}, else {"name": ...}; None when the row names no label.

    Meta's adlabels inputs take a label by id or by name. A row that is not an object, or has
    neither a usable id nor a nonblank name, cannot be sent back, so a full replacement or a copy
    built without it would drop that label.
    """
    if not isinstance(label, dict):
        return None
    for key in ("id", "name"):
        value = label.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            continue
        text = str(value).strip()
        if text:
            return {key: text}
    return None


def _label_copies(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Readable label rows with copies of one label kept once, and the label ids whose copies disagree.

    A copy without a name adds nothing and conflicts with nothing; the copy that carries the name is kept.
    """
    kept: dict[tuple[str, str], dict[str, Any]] = {}
    conflicting: list[str] = []
    for row in rows:
        identity = label_identity(row)
        key = next(iter(identity.items()))
        if key not in kept:
            kept[key] = row
            continue
        names = {str(copy.get("name")).strip() for copy in (kept[key], row) if isinstance(copy.get("name"), str)}
        if len(names) > 1 and key[1] not in conflicting:
            conflicting.append(key[1])
        if not isinstance(kept[key].get("name"), str) and isinstance(row.get("name"), str):
            kept[key] = row
    return list(kept.values()), conflicting


def read_label_set(raw: Any, *, more_pages: str) -> tuple[list[dict[str, Any]], str | None]:
    """Labels read from Meta (a list, or a page with data and paging), and why they are not the whole set.

    The reason is None only when every label was read: the page's data is a list, no further
    page is named (more_pages is the reason given when one is), and every row is a label that
    can be sent back (label_identity). Rows that cannot are counted, never dropped silently.

    An AdLabel has one id and one name (SDK 26.0.2 AdLabel), so rows with one id are copies of one
    label: copies that agree are kept once, and copies that name the label differently make the read
    incomplete, since which label a name refers to is then not known.
    """
    if isinstance(raw, list):
        raw = {"data": raw}
    rows, unreadable_rows, page_unreadable = read_collection_page(raw)
    if page_unreadable:
        return [], "Meta returned the labels in a shape this server could not read"
    readable = [row for row in rows if label_identity(row) is not None]
    unreadable_rows += len(rows) - len(readable)
    labels, conflicting = _label_copies(readable)
    paging = raw.get("paging")
    if isinstance(paging, dict) and paging.get("next"):
        return labels, more_pages
    if conflicting:
        return labels, (
            f"Meta listed label {conflicting[0]} more than once with different names, so which label each name "
            "refers to is not known"
        )
    if unreadable_rows:
        return labels, (
            f"{unreadable_rows} of the {unreadable_rows + len(readable)} labels Meta returned "
            f"{'is' if unreadable_rows == 1 else 'are'} not a label with an id or a name"
        )
    return labels, None


def _existing_labels(previous: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """The creative's labels read, and why that read is not the whole set (None when it is).

    A creative with no labels comes back without adlabels; anything else is read by read_label_set.
    """
    raw = previous.get("adlabels")
    if raw is None:
        return [], None
    return read_label_set(raw, more_pages=_MORE_LABELS_THAN_ONE_READ)


async def _update_creative_labels(
    client: Any,
    creative_id: str,
    payload: dict[str, Any],
    labels: list[dict[str, str]],
    operation: str,
) -> dict[str, Any]:
    """Apply a label set, add or remove after reading the creative's current labels."""
    previous = await client.get_object(creative_id, fields=[*CREATIVE_FIELDS, ADLABEL_READ_FIELD])
    if names_other_object(creative_id, previous):
        # An answer about another creative says nothing about this creative's labels: none are known.
        previous_labels: list[dict[str, Any]] = []
        unread_reason: str | None = (
            f"Meta's answer was about a different creative ({_graph_id_text(previous.get('id'))}), so none of "
            "this creative's labels are known"
        )
    else:
        previous_labels, unread_reason = _existing_labels(previous)
    read_complete = unread_reason is None
    shown_previous = [{key: str(label[key]) for key in ("id", "name") if label.get(key)} for label in previous_labels]
    expected: list[dict[str, Any]] | None
    if operation == "remove":
        if not read_complete:
            raise ValidationError(
                f"The existing labels of creative {creative_id} could not all be read: {unread_reason}. Removing a "
                "label sends the full remaining set, so labels that were not read would be lost. Nothing was changed. "
                "Use adlabels_operation=set with the complete list you want."
            )
        missing = [label for label in labels if not any(_label_matches(existing, label) for existing in previous_labels)]
        if missing:
            raise ValidationError(
                f"{len(missing)} of the adlabels to remove {'is' if len(missing) == 1 else 'are'} not on creative "
                f"{creative_id}, so nothing was changed. Read the creative's labels with get_creative first."
            )
        remaining = [label for label in previous_labels if not any(_label_matches(label, wanted) for wanted in labels)]
        expected = [label_identity(label) for label in remaining]
        payload["adlabels"] = expected
    elif operation == "add":
        expected = [*shown_previous, *labels] if read_complete else None
    else:
        expected = labels
    previous_response = {
        "name": previous.get("name"),
        "title": previous.get("title"),
        "body": previous.get("body"),
        "status": previous.get("status"),
        "adlabels": shown_previous,
    }
    labels_note: str | None = None
    if not read_complete:
        partial = (
            f"Only the first {ADLABEL_READ_LIMIT} labels could be read"
            if unread_reason == _MORE_LABELS_THAN_ONE_READ
            else f"The existing labels could not all be read ({unread_reason})"
        )
        labels_note = (
            f"{partial}, so previous.adlabels is partial"
            + ("; the add only adds labels, so the full resulting set is not known." if operation == "add" else ".")
        )
    # A rehearsal stops at the first change request below; it shows what was read, in the real response's form.
    attach(previous=previous_response, adlabels_read_complete=read_complete)
    if labels_note is not None:
        attach(adlabels_note=labels_note)
    if payload:
        await client.update_object(creative_id, data=payload)
    if operation == "add":
        try:
            await client.create_edge_object(creative_id, "adlabels", data={"adlabels": labels})
        except Exception as exc:
            if not payload:
                raise
            changed = _changed_fields(payload)
            note = f"Creative {creative_id} was already updated ({changed} changed) but the labels were not added:"
            if _outcome_unknown(exc):
                note = f"Creative {creative_id} was already updated ({changed} changed); the labels may or may not have been added:"
            wrapped = _with_context(exc, note)
            if wrapped is exc:
                raise
            raise wrapped from exc
    response = mutation_response(
        action="update_creative",
        target={"creative_id": creative_id},
        previous=previous_response,
        current={**payload, "adlabels": expected},
    )
    response["adlabels_operation"] = operation
    response["adlabels_read_complete"] = read_complete
    if labels_note is not None:
        response["adlabels_note"] = labels_note
    return response


# update_creative's named fields: the only payload keys an error may name. A key inside params
# may be a misplaced value (a token pasted as a key), so those are counted instead.
_UPDATE_CREATIVE_FIELDS = ("name", "title", "body", "status", "object_story_spec", "asset_feed_spec", "adlabels")


def _changed_fields(payload: dict[str, Any]) -> str:
    """The fields an update sent, for an error: named fields by name, any other key counted."""
    named = [key for key in _UPDATE_CREATIVE_FIELDS if key in payload]
    others = sum(1 for key in payload if key not in _UPDATE_CREATIVE_FIELDS)
    if others:
        named.append(f"{others} field{'' if others == 1 else 's'} from params")
    return ", ".join(named)


# current is the caller's own change as sent (master's contract), so it is shown as given.
@mcp_server.tool()
@keeps_call_secrets(SecretArguments(raw_specs=("object_story_spec", "asset_feed_spec", "params"), keep=(("current",),)))
@rehearsable(
    later_requests=(
        "Only when adlabels_operation is add and other fields are given too, even with the values they already "
        "have: after this update, a second request, POST <creative_id>/adlabels with the labels to add, follows. "
        "In every other case this is the only change request."
    )
)
async def update_creative(
    creative_id: str,
    name: str | None = None,
    title: str | None = None,
    body: str | None = None,
    status: str | None = None,
    object_story_spec: dict[str, Any] | None = None,
    asset_feed_spec: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    adlabels: list[dict[str, str]] | None = None,
    adlabels_operation: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Use this when the user already has a creative id and wants to change creative metadata or payload fields. adlabels with adlabels_operation set (replace all labels, the default), add, or remove changes the creative's ad labels; each label is {"name": ...} or {"id": ...}. dry_run returns what would be sent and sends nothing."""
    _refuse_payload_url_logins(object_story_spec=object_story_spec, asset_feed_spec=asset_feed_spec, params=params)
    if object_story_spec is not None:
        _ensure_v25_creative_payload(object_story_spec)
    if asset_feed_spec is not None:
        _ensure_v25_creative_payload(asset_feed_spec)
    operation: str | None = None
    labels: list[dict[str, str]] | None = None
    if adlabels is not None:
        labels = _normalize_adlabels(adlabels)
        operation = (blank_to_none(adlabels_operation) or "set").lower()
        if operation not in _ADLABEL_OPERATIONS:
            raise ValidationError(f"adlabels_operation must be one of {', '.join(_ADLABEL_OPERATIONS)}.")
        if operation in {"add", "remove"} and not labels:
            raise ValidationError(f"adlabels must name at least one label to {operation}.")
    elif blank_to_none(adlabels_operation) is not None:
        raise ValidationError("adlabels_operation needs adlabels.")
    payload: dict[str, Any] = {
        "name": OMIT,
        "title": OMIT,
        "body": OMIT,
        "status": OMIT,
        "object_story_spec": OMIT,
        "asset_feed_spec": OMIT,
    }
    if labels is not None:
        payload["adlabels"] = labels if operation == "set" else OMIT
    if name is not None:
        payload["name"] = name
    if title is not None:
        payload["title"] = title
    if body is not None:
        payload["body"] = body
    if status is not None:
        payload["status"] = status
    if object_story_spec is not None:
        payload["object_story_spec"] = object_story_spec
    if asset_feed_spec is not None:
        payload["asset_feed_spec"] = asset_feed_spec
    payload = merge_graph_payload(payload, params)
    if not payload and operation not in {"add", "remove"}:
        raise ValidationError("At least one field must be provided for update_creative.")
    client = get_graph_api_client()
    if labels is not None and operation is not None:
        return await _update_creative_labels(client, creative_id, payload, labels, operation)
    previous = await client.get_object(creative_id, fields=CREATIVE_FIELDS)
    previous_response = {
        "name": previous.get("name"),
        "title": previous.get("title"),
        "body": previous.get("body"),
        "status": previous.get("status"),
    }
    attach(previous=previous_response)
    await client.update_object(creative_id, data=payload)
    return mutation_response(
        action="update_creative",
        target={"creative_id": creative_id},
        previous=previous_response,
        current=payload,
    )


# Read under a rehearsal only, to show what a delete would remove: a short subset of the
# fields get_creative requests by default (a creative has no effective_status or parent id there).
_CREATIVE_DELETE_PREVIEW_FIELDS = ["id", "name", "status"]


@mcp_server.tool()
@rehearsable
async def delete_creative(creative_id: str, dry_run: bool = False) -> dict[str, Any]:
    """Use this only when the user explicitly wants to delete a creative instead of leaving it unused. dry_run reads the object and deletes nothing."""
    client = get_graph_api_client()
    if rehearsing():
        found = await client.get_object(creative_id, fields=_CREATIVE_DELETE_PREVIEW_FIELDS)
        refuse_read_about_other_object(creative_id, found, read="creative", needed_for="the dry run")
        attach(previous=found)
    result = await client.delete_object(creative_id)
    return {
        "ok": True,
        "action": "delete_creative",
        "target": {"creative_id": creative_id},
        "result": result,
    }


# One-step boost. Each objective lists the destinations it takes in one step; for each
# destination, the optimization goals Meta documents for it (the first is the default),
# what the ad set promotes, and what the post's call to action must be. Sources:
# - Campaign reference, Objective Mapping table (ad-campaign-group#odax-mapping):
#   awareness; engagement on a post or video; Messenger and WhatsApp; PHONE_CALL; instant
#   forms (ON_AD); sales and leads with a pixel; app promotion with application_id and
#   object_store_url.
# - Click to Instagram and click to WhatsApp guides (ad-creative/messaging-ads):
#   INSTAGRAM_DIRECT and WHATSAPP with CONVERSATIONS, billing IMPRESSIONS, promoted_object
#   page_id, and the call to action each shows for an existing Instagram post.
# - Use Posts as Instagram Ads guide: MESSAGE_PAGE with app_destination MESSENGER, or with
#   app_destination INSTAGRAM_DIRECT ("Click to Instagram"), on a post.
# - Call ads guide: PHONE_CALL with QUALITY_CALL, billing IMPRESSIONS, CALL_NOW with a tel: link.
# - Ad set reference: INSTAGRAM_PROFILE with VISIT_INSTAGRAM_PROFILE, and WEBSITE.
# - Ad set reference, ODAX restrictions table (the "API enum" rows): the further goals for
#   On Post, Traffic Website, Leads Website, Sales Website and App Promotion.
#   ONSITE_CONVERSIONS, also in that table, is not in the SDK's optimization goal enum.
# Combinations those pages do not show (for example OUTCOME_SALES with a messaging
# destination, where the guides and the mapping table disagree on the pixel) are not offered.
def _route(goals: tuple[str, ...], *, promoted: str | None = None, cta: str | None = None) -> dict[str, Any]:
    return {"goals": goals, "promoted": promoted, "cta": cta}


_ENGAGEMENT_MESSAGING_GOALS = ("CONVERSATIONS", "LINK_CLICKS")
_TRAFFIC_MESSAGING_GOALS = ("CONVERSATIONS", "LINK_CLICKS", "REACH", "IMPRESSIONS")
BOOST_OBJECTIVES: dict[str, dict[str | None, dict[str, Any]]] = {
    "OUTCOME_ENGAGEMENT": {
        "ON_POST": _route(("POST_ENGAGEMENT", "REACH", "IMPRESSIONS")),
        "ON_VIDEO": _route(("THRUPLAY", "TWO_SECOND_CONTINUOUS_VIDEO_VIEWS")),
        "INSTAGRAM_DIRECT": _route(_ENGAGEMENT_MESSAGING_GOALS, promoted="page", cta="message"),
        "WHATSAPP": _route(_ENGAGEMENT_MESSAGING_GOALS, promoted="page", cta="message"),
        "MESSENGER": _route(_ENGAGEMENT_MESSAGING_GOALS, promoted="page", cta="message"),
    },
    "OUTCOME_AWARENESS": {
        None: _route(("REACH", "IMPRESSIONS", "AD_RECALL_LIFT", "THRUPLAY", "TWO_SECOND_CONTINUOUS_VIDEO_VIEWS"), promoted="page"),
    },
    "OUTCOME_TRAFFIC": {
        "INSTAGRAM_PROFILE": _route(("VISIT_INSTAGRAM_PROFILE",)),
        "WEBSITE": _route(("LINK_CLICKS", "LANDING_PAGE_VIEWS", "IMPRESSIONS", "REACH"), cta="website"),
        "INSTAGRAM_DIRECT": _route(_TRAFFIC_MESSAGING_GOALS, promoted="page", cta="message"),
        "WHATSAPP": _route(_TRAFFIC_MESSAGING_GOALS, promoted="page", cta="message"),
        "MESSENGER": _route(_TRAFFIC_MESSAGING_GOALS, promoted="page", cta="message"),
        "PHONE_CALL": _route(("QUALITY_CALL", "LINK_CLICKS"), cta="call"),
    },
    "OUTCOME_SALES": {
        "WEBSITE": _route(
            ("OFFSITE_CONVERSIONS", "VALUE", "LANDING_PAGE_VIEWS", "LINK_CLICKS", "IMPRESSIONS", "REACH"),
            promoted="pixel", cta="website",
        ),
        "PHONE_CALL": _route(("QUALITY_CALL",), promoted="page", cta="call"),
    },
    "OUTCOME_LEADS": {
        "WEBSITE": _route(
            ("OFFSITE_CONVERSIONS", "LANDING_PAGE_VIEWS", "LINK_CLICKS", "IMPRESSIONS", "REACH"),
            promoted="pixel", cta="website",
        ),
        "ON_AD": _route(("LEAD_GENERATION", "QUALITY_LEAD"), promoted="page", cta="lead_form"),
        "WHATSAPP": _route(("CONVERSATIONS",), promoted="page", cta="message"),
        "PHONE_CALL": _route(("QUALITY_CALL",), promoted="page", cta="call"),
    },
    "OUTCOME_APP_PROMOTION": {
        None: _route(
            ("APP_INSTALLS", "LINK_CLICKS", "OFFSITE_CONVERSIONS", "APP_INSTALLS_AND_OFFSITE_CONVERSIONS", "VALUE"),
            promoted="app", cta="app",
        ),
    },
}
# App goals that optimize for an app event (VALUE: its purchase value), so the promoted object
# names the event: promoted_object reference, "application_id, object_store_url, and
# custom_event_type for mobile app events".
_APP_EVENT_GOALS = ("OFFSITE_CONVERSIONS", "APP_INSTALLS_AND_OFFSITE_CONVERSIONS", "VALUE")
# The call to action each messaging guide shows for an existing Instagram post.
BOOST_MESSAGE_CALLS_TO_ACTION: dict[str, dict[str, Any]] = {
    "INSTAGRAM_DIRECT": {"type": "INSTAGRAM_MESSAGE", "value": {"link": "https://www.instagram.com"}},
    "WHATSAPP": {"type": "WHATSAPP_MESSAGE", "value": {"link": "https://api.whatsapp.com/send", "app_destination": "WHATSAPP"}},
    "MESSENGER": {"type": "MESSAGE_PAGE", "value": {"app_destination": "MESSENGER"}},
}
# Call-to-action types tied to one destination; elsewhere they are refused.
_DESTINATION_CALL_TO_ACTIONS = {"INSTAGRAM_MESSAGE": "INSTAGRAM_DIRECT", "WHATSAPP_MESSAGE": "WHATSAPP", "MESSAGE_PAGE": "MESSENGER", "CALL_NOW": "PHONE_CALL"}
# Use Posts as Instagram Ads guide, "Click to Instagram": MESSAGE_PAGE whose value names
# INSTAGRAM_DIRECT is the Instagram message button, sent as written there.
BOOST_INSTAGRAM_MESSAGE_PAGE: dict[str, Any] = {"type": "MESSAGE_PAGE", "value": {"app_destination": "INSTAGRAM_DIRECT"}}
# Lead ads guide: the call-to-action types an instant form accepts.
BOOST_LEAD_FORM_CALL_TO_ACTIONS = ("APPLY_NOW", "DOWNLOAD", "GET_QUOTE", "LEARN_MORE", "SIGN_UP", "SUBSCRIBE")
_TEL_LINK = re.compile(r"^tel:\+[0-9]{6,15}$")
BOOST_DEFAULT_OBJECTIVE = "OUTCOME_ENGAGEMENT"
BOOST_DEFAULT_DURATION_DAYS = 6
BOOST_MAX_DURATION_DAYS = 365
BOOST_MIN_RUN = timedelta(hours=24)
BOOST_BILLING_EVENT = "IMPRESSIONS"
BOOST_BID_STRATEGY = "LOWEST_COST_WITHOUT_CAP"
# Campaign and ad set references: bid_amount is required with these two and means nothing without them.
BOOST_BID_STRATEGIES = ("LOWEST_COST_WITHOUT_CAP", "LOWEST_COST_WITH_BID_CAP", "COST_CAP")
_CAPPED_BID_STRATEGIES = {"LOWEST_COST_WITH_BID_CAP", "COST_CAP"}
# Campaign reference special_ad_categories values.
BOOST_SPECIAL_AD_CATEGORIES = (
    "NONE", "EMPLOYMENT", "HOUSING", "CREDIT", "ISSUES_ELECTIONS_POLITICS", "ONLINE_GAMBLING_AND_GAMING",
    "FINANCIAL_PRODUCTS_SERVICES",
)
BOOST_PARTNERSHIP_AD_FORMATS = (1, 2, 3)
BOOST_PAGE_LOOKUP_MAX_REQUESTS = 10
BOOST_PAGE_LOOKUP_PAGE_SIZE = 100
_MESSAGING_DESTINATIONS = frozenset(BOOST_MESSAGE_CALLS_TO_ACTION)
_DELETE_TOOL = {"campaign": "delete_campaign", "ad set": "delete_adset", "creative": "delete_creative", "ad": "delete_ad"}
_BUDGET_PARAMETERS = ("daily_budget", "lifetime_budget", "campaign_daily_budget", "campaign_lifetime_budget")


def _utc_now() -> datetime:
    return datetime.now(UTC)


# Without a start_time Meta starts the ad set when it creates it (the Click to Instagram
# guide documents that default), which is after this server sends the request. A computed
# end therefore gets this margin on top of duration_days, so the run is never shorter than
# asked. An ad set create is never retried and is cut off after META_REQUEST_TIMEOUT, so the
# margin is at least that timeout plus a minute.
BOOST_END_MARGIN = timedelta(minutes=5)


def _boost_end_margin() -> timedelta:
    """The safety margin added to an end computed from duration_days when Meta picks the start."""
    return max(BOOST_END_MARGIN, timedelta(seconds=get_settings().request_timeout) + timedelta(minutes=1))


def _computed_boost_end(days: int) -> datetime:
    """The end for a run of days that starts when Meta creates the ad set, fixed now: whole seconds, rounded up."""
    return _ceil_second(_utc_now() + timedelta(days=days) + _boost_end_margin())


def _ceil_second(moment: datetime) -> datetime:
    """moment rounded up to a whole second (unchanged when it already is one)."""
    whole = moment.replace(microsecond=0)
    return whole if whole == moment else whole + timedelta(seconds=1)


def _upper(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be text.")
    return blank_to_none(value.strip().upper())


def _boost_billing_events(goal: str, destination: str | None) -> tuple[str, ...]:
    """Billing events for a goal, from Meta's optimization goal and billing event table.

    The messaging and call ads guides require IMPRESSIONS for their destinations. The
    table (bidding/overview/billing-events) pairs each of LINK_CLICKS, THRUPLAY and
    TWO_SECOND_CONTINUOUS_VIDEO_VIEWS with itself as a billing event. POST_ENGAGEMENT
    billing ("not an option" since v2.11) and VIDEO_VIEWS billing (in no labelled row)
    are not offered.
    """
    allowed = [BOOST_BILLING_EVENT]
    if destination in _MESSAGING_DESTINATIONS or destination == "PHONE_CALL":
        return tuple(allowed)
    if goal in ("LINK_CLICKS", "THRUPLAY", "TWO_SECOND_CONTINUOUS_VIDEO_VIEWS"):
        allowed.append(goal)
    return tuple(allowed)


def _boost_route(objective: str | None, destination_type: str | None) -> tuple[str, str | None, dict[str, Any]]:
    """Resolve objective and destination, or refuse before any request."""
    resolved_objective = _upper(objective, "objective") or BOOST_DEFAULT_OBJECTIVE
    if resolved_objective not in BOOST_OBJECTIVES:
        raise ValidationError(
            f"objective must be one of {', '.join(BOOST_OBJECTIVES)} in one-step mode; for anything else create the "
            "campaign and ad set first and pass adset_id."
        )
    destinations = BOOST_OBJECTIVES[resolved_objective]
    requested = _upper(destination_type, "destination_type")
    if requested is None:
        destination = next(iter(destinations))
    else:
        destination = requested
        if None in destinations:
            raise ValidationError(f"{resolved_objective} takes no destination_type in one-step mode; leave it out.")
        if destination not in destinations:
            raise ValidationError(
                f"destination_type for {resolved_objective} must be one of {', '.join(str(key) for key in destinations)} "
                "in one-step mode."
            )
    return resolved_objective, destination, destinations[destination]


def _cta_type(call_to_action: dict[str, Any] | None) -> str | None:
    return str(call_to_action.get("type")).strip().upper() if isinstance(call_to_action, dict) else None


def _cta_value(call_to_action: dict[str, Any] | None) -> dict[str, Any]:
    value = call_to_action.get("value") if isinstance(call_to_action, dict) else None
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("call_to_action.value must be an object.")
    return value


def _boost_call_to_action(
    kind: str | None,
    objective: str,
    destination: str | None,
    call_to_action: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, bool]:
    """The call to action sent with the post, and whether this tool built it."""
    cta_type = _cta_type(call_to_action)
    value = _cta_value(call_to_action)
    tied = _DESTINATION_CALL_TO_ACTIONS.get(cta_type or "")
    # MESSAGE_PAGE goes where its value.app_destination says: Instagram Direct for the guide's
    # "Click to Instagram" form, otherwise Messenger.
    instagram_message_page = (
        cta_type == "MESSAGE_PAGE"
        and value.get("app_destination") == BOOST_INSTAGRAM_MESSAGE_PAGE["value"]["app_destination"]
    )
    if instagram_message_page:
        tied = "INSTAGRAM_DIRECT"
    if tied is not None and tied != destination:
        if instagram_message_page:
            raise ValidationError(
                "call_to_action type MESSAGE_PAGE with value.app_destination INSTAGRAM_DIRECT needs destination_type "
                "INSTAGRAM_DIRECT."
            )
        hint = (
            " (with value {\"app_destination\": \"INSTAGRAM_DIRECT\"} it needs destination_type INSTAGRAM_DIRECT)"
            if cta_type == "MESSAGE_PAGE" else ""
        )
        raise ValidationError(f"call_to_action type {cta_type} needs destination_type {tied}{hint}.")
    if kind == "message":
        expected = BOOST_INSTAGRAM_MESSAGE_PAGE if instagram_message_page else BOOST_MESSAGE_CALLS_TO_ACTION[destination]
        if call_to_action is None:
            return deepcopy(expected), True
        if value and value != expected["value"]:
            raise ValidationError(
                f"For {destination} this tool sends the call to action Meta's guide shows for an Instagram post; "
                "leave call_to_action.value out."
            )
        return deepcopy(expected), False
    if kind == "website":
        link = value.get("link")
        if not is_http_url(link):
            raise ValidationError(
                f"{objective} with destination {destination} sends people to a website, so call_to_action "
                "needs a website link, for example {\"type\": \"LEARN_MORE\", \"value\": {\"link\": \"https://...\"}}."
            )
        return call_to_action, False
    if kind == "lead_form":
        form_id = value.get("lead_gen_form_id")
        if cta_type not in BOOST_LEAD_FORM_CALL_TO_ACTIONS or not isinstance(form_id, (str, int)) or isinstance(form_id, bool) or not str(form_id).strip().isdigit():
            raise ValidationError(
                "destination_type ON_AD (instant form) needs call_to_action with a type from "
                f"{', '.join(BOOST_LEAD_FORM_CALL_TO_ACTIONS)} and value.lead_gen_form_id, the numeric form id, "
                "for example {\"type\": \"SIGN_UP\", \"value\": {\"lead_gen_form_id\": \"123\"}}."
            )
        if set(value) - {"lead_gen_form_id"}:
            raise ValidationError("For an instant form, call_to_action.value takes only lead_gen_form_id.")
        return {"type": cta_type, "value": {"lead_gen_form_id": str(form_id).strip()}}, False
    if kind == "call":
        link = value.get("link")
        if cta_type != "CALL_NOW" or not isinstance(link, str) or not _TEL_LINK.match(link.strip()) or set(value) - {"link"}:
            raise ValidationError(
                "destination_type PHONE_CALL needs call_to_action {\"type\": \"CALL_NOW\", \"value\": {\"link\": "
                "\"tel:\" followed by the phone number with its country code, for example tel:+15551234567}}."
            )
        return {"type": "CALL_NOW", "value": {"link": link.strip()}}, False
    if kind == "app":
        link = value.get("link")
        if call_to_action is None or not is_http_url(link):
            raise ValidationError(
                "OUTCOME_APP_PROMOTION needs call_to_action with the app's store link, for example "
                "{\"type\": \"INSTALL_MOBILE_APP\", \"value\": {\"link\": \"https://play.google.com/store/apps/details?id=...\"}}."
            )
        return call_to_action, False
    return call_to_action, False


def _boost_promoted_object(
    kind: str | None,
    objective: str,
    destination: str | None,
    goal: str,
    promoted_object: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Check promoted_object for the route; page-based routes get page_id added once the Page is known."""
    if kind == "pixel":
        if not isinstance(promoted_object, dict) or not promoted_object.get("pixel_id") or not blank_to_none(str(promoted_object.get("custom_event_type") or "")):
            raise ValidationError(
                f"{objective} needs promoted_object with pixel_id and custom_event_type, for example "
                "{\"pixel_id\": \"123\", \"custom_event_type\": \"PURCHASE\"}."
            )
        if not str(promoted_object["pixel_id"]).strip().isdigit():
            raise ValidationError("promoted_object.pixel_id must be a numeric pixel id.")
        _refuse_url_logins(promoted_object, "promoted_object")
        return promoted_object
    if kind == "app":
        application_id = promoted_object.get("application_id") if isinstance(promoted_object, dict) else None
        store_url = promoted_object.get("object_store_url") if isinstance(promoted_object, dict) else None
        if application_id is None or not str(application_id).strip().isdigit() or isinstance(application_id, bool):
            raise ValidationError(
                "OUTCOME_APP_PROMOTION needs promoted_object with application_id (numeric) and object_store_url, for "
                "example {\"application_id\": \"123\", \"object_store_url\": \"https://play.google.com/store/apps/details?id=...\"}."
            )
        if not is_http_url(store_url):
            raise ValidationError("promoted_object.object_store_url must be the app's http(s) store address.")
        if goal in _APP_EVENT_GOALS and not blank_to_none(str(promoted_object.get("custom_event_type") or "")):
            raise ValidationError(
                f"optimization_goal {goal} for an app needs promoted_object.custom_event_type, the app event "
                "to optimize for (Meta's ad set reference)."
            )
        _refuse_url_logins(promoted_object, "promoted_object")
        return promoted_object
    if kind == "page":
        if promoted_object is None:
            return {}
        if destination == "WHATSAPP" and isinstance(promoted_object, dict) and set(promoted_object) <= {"whatsapp_phone_number"}:
            number = promoted_object.get("whatsapp_phone_number")
            if number is not None and not (isinstance(number, str) and re.fullmatch(r"\+?[0-9]{6,15}", number.strip())):
                raise ValidationError("promoted_object.whatsapp_phone_number must be a phone number with its country code.")
            return {key: value.strip() for key, value in promoted_object.items() if isinstance(value, str)}
        allowed = " (only whatsapp_phone_number may be added)" if destination == "WHATSAPP" else ""
        raise ValidationError(
            f"promoted_object for {destination or objective} is the Page, set from page_id{allowed}; leave it out."
        )
    if promoted_object is not None:
        raise ValidationError(
            f"promoted_object does not apply to {objective}"
            + (f" with destination {destination}" if destination else "")
            + " in one-step mode."
        )
    return None


def _is_no_end(value: Any) -> bool:
    """end_time 0 (or "0"): the ad set reference's value for an ongoing daily-budget ad set with no end date."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value == 0
    return isinstance(value, str) and value.strip().isdigit() and int(value.strip()) == 0


# Ad set reference, end_time: "When creating a set with a daily budget, specify end_time=0".
_DAILY_BUDGET_PARAMETERS = ("daily_budget", "campaign_daily_budget")


def _boost_time(value: Any, field_name: str) -> tuple[Any, datetime]:
    """A one-step time (ISO 8601 with a UTC offset, or Unix seconds): what is sent, and when it is."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValidationError(f"{field_name} must be an ISO 8601 time with a UTC offset (2026-12-01T00:00:00-05:00) or Unix seconds.")
    if isinstance(value, int) or value.strip().isdigit():
        seconds = int(value if isinstance(value, int) else value.strip())
        if seconds <= 0:
            raise ValidationError(f"{field_name} must be a positive Unix time.")
        return seconds, datetime.fromtimestamp(seconds, UTC)
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValidationError(
            f"{field_name} must be an ISO 8601 time with a UTC offset (2026-12-01T00:00:00-05:00) or Unix seconds."
        ) from None
    if parsed.tzinfo is None:
        raise ValidationError(
            f"{field_name} needs a UTC offset or Z (for example 2026-12-01T00:00:00-05:00) so the ad set does not "
            "run at the wrong hour."
        )
    return text, parsed


@dataclass(slots=True)
class _BoostSettings:
    """Everything a one-step boost sends, checked before any request."""

    objective: str
    destination: str | None
    route: dict[str, Any]
    goal: str
    billing_event: str
    bid_strategy: str
    bid_amount: float | None
    budget_parameter: str
    budget: float
    promoted_object: dict[str, Any] | None
    call_to_action: dict[str, Any] | None
    call_to_action_built: bool
    special_ad_categories: list[str]
    buying_type: str | None
    start_sent: Any
    end_sent: Any
    end_computed: bool
    days: int | None
    no_end: bool
    targeting: dict[str, Any]
    given: set[str]


def _boost_settings(
    *,
    objective: str | None,
    destination_type: str | None,
    optimization_goal: str | None,
    billing_event: str | None,
    bid_strategy: str | None,
    bid_amount: float | None,
    budgets: dict[str, float | None],
    promoted_object: dict[str, Any] | None,
    call_to_action: dict[str, Any] | None,
    special_ad_categories: Any,
    buying_type: str | None,
    start_time: Any,
    end_time: Any,
    duration_days: int | None,
    targeting: dict[str, Any] | None,
) -> _BoostSettings:
    """Check every one-step input against Meta's documented combinations; nothing is sent."""
    given_budgets = {name: value for name, value in budgets.items() if value is not None}
    if not given_budgets:
        raise ValidationError(
            "daily_budget (account currency, major units) is required when adset_id is omitted, or instead one of "
            "lifetime_budget, campaign_daily_budget or campaign_lifetime_budget; this tool does not pick a budget for you."
        )
    if len(given_budgets) > 1:
        raise ValidationError(
            f"Give one budget, not {', '.join(given_budgets)}: an ad set daily or lifetime budget, or a campaign daily "
            "or lifetime budget."
        )
    budget_parameter, budget = next(iter(given_budgets.items()))
    validate_positive_amount(budget, field_name=budget_parameter)
    if not isinstance(targeting, dict) or not targeting:
        raise ValidationError("targeting is required when adset_id is omitted, for example {\"geo_locations\": {\"countries\": [\"US\"]}}.")
    resolved_objective, destination, route = _boost_route(objective, destination_type)
    goal = _upper(optimization_goal, "optimization_goal") or route["goals"][0]
    if goal not in route["goals"]:
        place = f"{resolved_objective} with destination {destination}" if destination else resolved_objective
        raise ValidationError(f"optimization_goal for {place} must be one of {', '.join(route['goals'])} in one-step mode.")
    billing = _upper(billing_event, "billing_event") or BOOST_BILLING_EVENT
    allowed_billing = _boost_billing_events(goal, destination)
    if billing not in allowed_billing:
        raise ValidationError(f"billing_event for optimization_goal {goal} must be {' or '.join(allowed_billing)}.")
    strategy = _upper(bid_strategy, "bid_strategy") or BOOST_BID_STRATEGY
    if strategy not in BOOST_BID_STRATEGIES:
        raise ValidationError(
            f"bid_strategy must be one of {', '.join(BOOST_BID_STRATEGIES)} in one-step mode; a minimum return on ad "
            "spend needs bid constraints, so use create_ad_set for it."
        )
    if strategy in _CAPPED_BID_STRATEGIES and bid_amount is None:
        raise ValidationError(f"bid_strategy {strategy} needs bid_amount (account currency, major units).")
    if strategy not in _CAPPED_BID_STRATEGIES and bid_amount is not None:
        raise ValidationError("bid_amount needs bid_strategy LOWEST_COST_WITH_BID_CAP or COST_CAP.")
    if bid_amount is not None:
        validate_positive_amount(bid_amount, field_name="bid_amount")
    if promoted_object is not None and not isinstance(promoted_object, dict):
        raise ValidationError("promoted_object must be an object, for example {\"pixel_id\": \"123\", \"custom_event_type\": \"PURCHASE\"}.")
    promoted = _boost_promoted_object(route["promoted"], resolved_objective, destination, goal, promoted_object)
    cta, built = _boost_call_to_action(route["cta"], resolved_objective, destination, call_to_action)
    categories: list[str] = []
    if special_ad_categories is not None:
        values = coerce_csv_string_list(special_ad_categories)
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValidationError(f"special_ad_categories must list values from {', '.join(BOOST_SPECIAL_AD_CATEGORIES)}.")
        categories = list(dict.fromkeys(value.strip().upper() for value in values if value.strip()))
        unknown = [value for value in categories if value not in BOOST_SPECIAL_AD_CATEGORIES]
        if unknown:
            raise ValidationError(
                f"special_ad_categories has {len(unknown)} unknown value(s); use {', '.join(BOOST_SPECIAL_AD_CATEGORIES)}."
            )
        if "NONE" in categories and len(categories) > 1:
            raise ValidationError("special_ad_categories NONE cannot be combined with another category.")
    resolved_buying_type = _upper(buying_type, "buying_type")
    if resolved_buying_type == "RESERVED":
        raise ValidationError(
            "buying_type RESERVED (reach and frequency) needs a reserved prediction whose budget and schedule the ad set "
            "must match, which one-step mode cannot plan; create the campaign and ad set first and pass adset_id."
        )
    if resolved_buying_type not in (None, "AUCTION"):
        raise ValidationError("buying_type must be AUCTION in one-step mode.")
    now = _utc_now()
    start_sent, start_at = (None, now) if start_time is None else _boost_time(start_time, "start_time")
    if start_time is not None and start_at < now - timedelta(minutes=1):
        raise ValidationError("start_time is in the past; omit it to start when Meta creates the ad set.")
    if end_time is not None and duration_days is not None:
        raise ValidationError("Give end_time or duration_days, not both.")
    days: int | None = None
    no_end = end_time is not None and _is_no_end(end_time)
    end_at: datetime | None = None
    if no_end:
        if budget_parameter not in _DAILY_BUDGET_PARAMETERS:
            raise ValidationError(
                "end_time 0 means no end date, which Meta allows only with a daily budget; a lifetime budget needs a "
                "real end_time."
            )
        # Sent as 0, the ad set reference's value; there is no run length to check.
        end_sent = 0
    elif end_time is not None:
        end_sent, end_at = _boost_time(end_time, "end_time")
    else:
        days = BOOST_DEFAULT_DURATION_DAYS if duration_days is None else duration_days
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= BOOST_MAX_DURATION_DAYS:
            raise ValidationError(f"duration_days must be a whole number from 1 to {BOOST_MAX_DURATION_DAYS}.")
        # Sent in whole seconds, rounded up: a clock (or a start_time) with a fraction of a
        # second must never make the run shorter than the days asked for. Without a
        # start_time this is only the value shown if the request were sent now: the end is
        # computed again immediately before the ad set is created (_boost_one_step).
        end_at = _ceil_second(start_at + timedelta(days=days)) if start_time is not None else _computed_boost_end(days)
        end_sent = end_at.isoformat()
    # Both checks compare the exact start (with its fraction of a second) and the exact end.
    if end_at is not None and end_at - start_at < BOOST_MIN_RUN:
        raise ValidationError("end_time must be at least 24 hours after the start (start_time, or now when it is omitted).")
    # A computed end is at most days (already checked) plus the rounding up and, without a
    # start_time, the safety margin above.
    if end_time is not None and end_at is not None and end_at - start_at > timedelta(days=BOOST_MAX_DURATION_DAYS):
        raise ValidationError(f"The ad set can run for at most {BOOST_MAX_DURATION_DAYS} days.")
    given = {
        name for name, value in (
            ("objective", objective), ("destination_type", blank_to_none(destination_type) if isinstance(destination_type, str) else destination_type),
            ("optimization_goal", optimization_goal), ("billing_event", billing_event), ("bid_strategy", bid_strategy),
            ("special_ad_categories", special_ad_categories), ("buying_type", buying_type), ("start_time", start_time),
            ("duration_days", duration_days),
        ) if value is not None
    }
    return _BoostSettings(
        objective=resolved_objective, destination=destination, route=route, goal=goal, billing_event=billing,
        bid_strategy=strategy, bid_amount=bid_amount, budget_parameter=budget_parameter, budget=budget,
        promoted_object=promoted, call_to_action=cta, call_to_action_built=built, special_ad_categories=categories,
        buying_type=resolved_buying_type, start_sent=start_sent, end_sent=end_sent, end_computed=end_time is None,
        days=days, no_end=no_end, targeting=targeting, given=given,
    )


def _graph_id_text(value: Any) -> str | None:
    """An id read from Meta as text (Graph ids are text; a whole number is read as the same id), or None."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    if isinstance(value, int) and value < 0:
        return None
    return str(value).strip() or None


def created_id(answer: Any, *, known: Any = ()) -> str | None:
    """The id of the object a create just made (new_object_id), or None when the answer cannot give it.

    None when the answer names no id; for anything that is not an id (true or false, a fraction,
    a negative number, text that is not digits, an object, a list), which is never turned into
    text and used; and for an id in known, an object the call already knows as something else.
    Read live: the creatives, ads, campaigns, ad sets and videos Meta created answered with their
    new id as digits, which is always read.
    """
    return new_object_id(answer.get("id"), known=known) if isinstance(answer, dict) else None


def created_id_missing(answer: Any) -> bool:
    """Whether a create's answer names no id at all (as opposed to naming something that is not an id)."""
    value = answer.get("id") if isinstance(answer, dict) else None
    return value is None or (isinstance(value, str) and not value.strip())


def created_id_problem(answer: Any) -> str:
    """Why created_id found no id, for an error: none was returned, or what was returned is not one (never shown)."""
    if created_id_missing(answer):
        return "Meta returned no id."
    return "Meta's answer held something that is not an id where the new object's id belongs (not shown)."


def known_object_named(answer: Any, known: Iterable[tuple[str, Any]]) -> tuple[str, str] | None:
    """Which object the call already knows a create's answer named as its new object: (kind, id), or None.

    known lists (kind, id) pairs, such as ("account", "act_1"). Compared by value
    (same_object_id), so "123", 123, " 123 " and act_123 are one object. Used to say which
    object it was after created_id found no usable id.
    """
    value = answer.get("id") if isinstance(answer, dict) else None
    return next(((kind, str(known_id)) for kind, known_id in known if same_object_id(known_id, value)), None)


async def _page_for_instagram_account(client: Any, instagram_account_id: str) -> tuple[str, dict[str, Any]]:
    """Find the one Page whose instagram_business_account is this Instagram account.

    Reads the token user's Pages (me/accounts, the Page field instagram_business_account),
    page by page with a request cap. Only a complete read with exactly one match is used.

    A Page has one id and one linked Instagram account (SDK 26.0.2 Page: id string,
    instagram_business_account a single IGUser), and me/accounts lists one node per Page with the
    caller's roles as a tasks list on it, so two rows with one Page id are copies. Copies that agree
    are one Page; a Page whose copies report different links, or a row whose id or link cannot be
    read, makes the lookup incomplete, so no Page is inferred and page_id must be passed.
    """
    links: dict[str, set[str | None]] = {}
    cursors: set[str] = set()
    params: dict[str, Any] = {"limit": BOOST_PAGE_LOOKUP_PAGE_SIZE}
    requests = 0
    complete = False
    stop_reason = f"the read stopped at this server's {BOOST_PAGE_LOOKUP_MAX_REQUESTS}-request limit"
    unreadable = 0
    while requests < BOOST_PAGE_LOOKUP_MAX_REQUESTS:
        payload = await client.list_objects("me", "accounts", fields=["id", "instagram_business_account"], params=dict(params))
        requests += 1
        rows, unreadable_rows, page_unreadable = read_collection_page(payload)
        if page_unreadable:
            # Pages may have been there: never read as an empty or last page.
            stop_reason = "Meta returned a page of the list in a shape this server could not read"
            break
        unreadable += unreadable_rows
        for page in rows:
            page_id = _graph_id_text(page.get("id"))
            linked = page.get("instagram_business_account")
            # Absent (the Page has no linked account) is a readable "no link"; a link object must carry an id.
            link = _graph_id_text(linked.get("id")) if isinstance(linked, dict) else None
            if page_id is None or (linked is not None and link is None):
                unreadable += 1  # Which Page it is, or which account it links, is not known.
                continue
            links.setdefault(page_id, set()).add(link)
        paging = payload.get("paging")
        if not isinstance(paging, dict) or not paging.get("next"):
            complete = True
            break
        cursor = (paging.get("cursors") or {}).get("after") if isinstance(paging.get("cursors"), dict) else None
        if not cursor:
            stop_reason = "Meta said more Pages exist but gave no cursor to read them"
            break
        if cursor in cursors:
            stop_reason = "Meta repeated a page cursor"
            break
        cursors.add(cursor)
        params["after"] = cursor
    if complete and unreadable:
        # An entry that could not be read may be another Page linked to this account.
        complete = False
        stop_reason = (
            f"{unreadable} {'entry' if unreadable == 1 else 'entries'} in it could not be read, and any of them could "
            "be a Page linked to this Instagram account"
        )
    matches = [page_id for page_id, seen in links.items() if instagram_account_id in seen]
    conflicting = [page_id for page_id in matches if len(links[page_id]) > 1]
    if complete and conflicting:
        # Copies of one Page that disagree about its link: which account it links is not known.
        complete = False
        stop_reason = (
            f"Meta listed Page {conflicting[0]} more than once with different Instagram accounts, so its link is not known"
        )
    pages_read = len(links)
    lookup = {"source": "me/accounts instagram_business_account", "pages_read": pages_read, "requests": requests, "complete": complete}
    if complete and len(matches) == 1:
        return matches[0], lookup
    if len(matches) > 1:
        reason = f"{len(matches)} Pages list this Instagram account"
    elif not complete:
        reason = f"the list of your Pages could not be read completely ({stop_reason})"
    else:
        reason = f"none of the {pages_read} Pages this token manages lists this Instagram account as its instagram_business_account"
    raise ValidationError(
        f"page_id is required: it could not be found from instagram_account_id because {reason}. Nothing was created; "
        "pass page_id, the Facebook Page linked to the Instagram account."
    )


def _boost_creative_spec(
    *,
    page_id: str | None,
    instagram_account_id: str,
    media_id: str | None,
    ad_code: str | None,
    call_to_action: dict[str, Any] | None,
    url_tags: str | None,
    sponsor_page_id: str | None,
    sponsor_instagram_account_id: str | None,
    partnership_ad_format: int | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """The creative for the post, and any Partnership Ad defaults applied.

    With a creator's Partnership Ad code the post is named by the code (branded_content
    instagram_boost_post_access_token) and the brand is named as sponsor on Facebook and
    Instagram, as in Meta's "Boost Existing Instagram Media as Partnership Ads" guide.
    """
    spec: dict[str, Any] = {"object_id": page_id}
    defaults: dict[str, str] = {}
    if ad_code is None:
        spec["instagram_user_id"] = instagram_account_id
        spec["source_instagram_media_id"] = media_id
    if call_to_action is not None:
        spec["call_to_action"] = call_to_action
    if blank_to_none(url_tags):
        spec["url_tags"] = blank_to_none(url_tags)
    sponsor_page = blank_to_none(sponsor_page_id)
    sponsor_instagram = blank_to_none(sponsor_instagram_account_id)
    if ad_code is not None:
        if sponsor_page is None:
            sponsor_page = page_id
            defaults["sponsor_page_id"] = f"{page_id} (page_id)"
        if sponsor_instagram is None:
            sponsor_instagram = instagram_account_id
            defaults["sponsor_instagram_account_id"] = f"{instagram_account_id} (instagram_account_id)"
        branded: dict[str, Any] = {"instagram_boost_post_access_token": ad_code}
        if partnership_ad_format is not None:
            branded["ad_format"] = partnership_ad_format
        spec["branded_content"] = branded
    if sponsor_page:
        spec["facebook_branded_content"] = {"sponsor_page_id": sponsor_page}
    if sponsor_instagram:
        spec["instagram_branded_content"] = {"sponsor_id": sponsor_instagram}
    if ad_code is None and partnership_ad_format is not None:
        spec["branded_content"] = {"ad_format": partnership_ad_format}
    return spec, defaults


def _without_ad_code(spec: dict[str, Any]) -> dict[str, Any]:
    """A creative spec for display: the creator's Partnership Ad code is never shown."""
    branded = spec.get("branded_content")
    if not isinstance(branded, dict) or not PARTNERSHIP_CODE_FIELDS & set(branded):
        return spec
    hidden = {key: PARTNERSHIP_CODE_SHOWN for key in PARTNERSHIP_CODE_FIELDS if key in branded}
    return {**spec, "branded_content": {**branded, **hidden}}


def _boost_created_message(
    created: list[tuple[str, str]], failed_step: str, reason: str, *, unknown: bool = False
) -> str:
    """Name every object already created so it can be found and removed.

    unknown: the failed step's request got no clear answer, so Meta may have created that
    object too; the message never says it was not created.
    """
    if unknown:
        head = (
            f"Creating the {failed_step} got no clear answer, so Meta may have created it; look for it in the "
            f"account before retrying: {reason}"
        )
    elif not created:
        return f"Creating the {failed_step} failed and nothing was created: {reason}"
    else:
        head = f"Creating the {failed_step} failed: {reason}"
    if not created:
        return f"{head} Nothing else was created."
    listed = "; ".join(f"{kind} {object_id} (PAUSED, remove with {_DELETE_TOOL[kind]})" for kind, object_id in created)
    return (
        f"{head} Already created, all paused so nothing is spending: {listed}. "
        "Delete them in reverse order (ad, creative, ad set, campaign) or reuse them."
    )


def _boost_schedule(settings: _BoostSettings, end_sent: Any, *, fixed_when_sent: bool, sent: bool) -> dict[str, Any]:
    """The ad set's schedule as sent (or, in a plan, as it would be sent), and how a computed end is fixed."""
    schedule: dict[str, Any] = {
        "start_time": (
            settings.start_sent if settings.start_sent is not None
            else "when Meta creates the ad set (no start_time sent)"
        ),
        "end_time": end_sent,
        "end_time_fixed_when_sent": fixed_when_sent,
    }
    if settings.no_end:
        schedule["no_end_date"] = True
        schedule["note"] = (
            f"end_time 0 {'was' if sent else 'would be'} sent: Meta's value for an ongoing daily-budget ad set. The ad "
            "set has no end date and runs until it is paused or given an end_time."
        )
    if fixed_when_sent:
        margin = int(_boost_end_margin().total_seconds())
        days = f"{settings.days} day{'' if settings.days == 1 else 's'}"
        basis = (
            f"duration_days ({days}) plus a {margin}-second safety margin, counted from that moment, because Meta "
            f"starts the ad set when it creates it, after the request leaves. The run is longer than {days} by at "
            "most the margin."
        )
        schedule["safety_margin_seconds"] = margin
        schedule["note"] = (
            f"end_time was computed immediately before the ad set request was sent: {basis} end_time is the value sent."
            if sent else
            f"end_time is computed immediately before the ad set request is sent: {basis} The end_time shown is what "
            "would be sent if it were sent now; a later call sends a later end_time."
        )
    return schedule


async def _boost_one_step(
    client_factory: Any,
    *,
    account_id: str,
    media_id: str | None,
    instagram_account_id: str,
    page_id: str | None,
    ad_name: str,
    creative_for: Any,
    settings: _BoostSettings,
    plan_only: bool,
    input_objects: tuple[tuple[str, Any], ...] = (),
) -> dict[str, Any]:
    """Create campaign, ad set, creative and ad, all paused, or return the plan.

    input_objects lists (kind, id) for the objects the call names; with the Page (given or
    found), none of them can be an object this call creates.
    """
    client = client_factory()
    currency = await resolve_account_currency(client, account_id)
    budget_minor = to_minor_units(settings.budget, currency, field_name=settings.budget_parameter)
    bid_minor = (
        to_minor_units(settings.bid_amount, currency, field_name="bid_amount") if settings.bid_amount is not None else None
    )
    page_lookup: dict[str, Any] | None = None
    if page_id is None:
        try:
            page_id, page_lookup = await _page_for_instagram_account(client, instagram_account_id)
        except (MetaApiError, RateLimitError) as exc:
            exc.message = (
                f"Finding page_id from instagram_account_id failed, so nothing was created; pass page_id. Reason: {exc.message}"
            )
            raise
    creative_spec, partnership_defaults = creative_for(page_id, settings.call_to_action)
    campaign_level = settings.budget_parameter.startswith("campaign_")
    budget_field = "daily_budget" if settings.budget_parameter.endswith("daily_budget") else "lifetime_budget"
    campaign_data: dict[str, Any] = {
        "name": f"{ad_name} campaign",
        "objective": settings.objective,
        "status": "PAUSED",
        "special_ad_categories": settings.special_ad_categories,
    }
    if settings.buying_type is not None:
        campaign_data["buying_type"] = settings.buying_type
    if campaign_level:
        campaign_data[budget_field] = budget_minor
        campaign_data["bid_strategy"] = settings.bid_strategy
    else:
        campaign_data["is_adset_budget_sharing_enabled"] = False
    adset_data: dict[str, Any] = {"name": f"{ad_name} ad set", "campaign_id": "<campaign id>"}
    if not campaign_level:
        adset_data[budget_field] = budget_minor
    adset_data.update({
        "billing_event": settings.billing_event,
        "optimization_goal": settings.goal,
    })
    if not campaign_level:
        adset_data["bid_strategy"] = settings.bid_strategy
    if bid_minor is not None:
        adset_data["bid_amount"] = bid_minor
    adset_data["targeting"] = settings.targeting
    # A computed end with no start_time is fixed at the moment of sending (see _boost_end_margin);
    # until then it is shown as it would be sent now, after the reads above.
    end_fixed_when_sent = settings.start_sent is None and settings.end_computed and settings.days is not None
    end_sent = _computed_boost_end(settings.days).isoformat() if end_fixed_when_sent else settings.end_sent
    if settings.start_sent is not None:
        adset_data["start_time"] = settings.start_sent
    adset_data["end_time"] = end_sent
    adset_data["status"] = "PAUSED"
    if settings.destination:
        adset_data["destination_type"] = settings.destination
    if settings.route["promoted"] == "page":
        adset_data["promoted_object"] = {"page_id": page_id, **(settings.promoted_object or {})}
    elif settings.promoted_object is not None:
        adset_data["promoted_object"] = settings.promoted_object
    creative_data = {"name": f"{ad_name} creative", **creative_spec}
    ad_data = {"name": ad_name, "adset_id": "<ad set id>", "creative": {"creative_id": "<creative id>"}, "status": "PAUSED"}
    given = settings.given
    defaults: dict[str, Any] = {
        "objective": settings.objective if "objective" not in given else None,
        "destination_type": settings.destination if "destination_type" not in given and settings.destination else None,
        "optimization_goal": settings.goal if "optimization_goal" not in given else None,
        "billing_event": settings.billing_event if "billing_event" not in given else None,
        "bid_strategy": (
            (f"{settings.bid_strategy} (on the campaign)" if campaign_level else settings.bid_strategy)
            if "bid_strategy" not in given else None
        ),
        "special_ad_categories": [] if "special_ad_categories" not in given else None,
        "buying_type": "AUCTION (Meta's default; not sent)" if "buying_type" not in given else None,
        "is_adset_budget_sharing_enabled": False if not campaign_level else None,
        "start_time": "when Meta creates the ad set (no start_time sent)" if settings.start_sent is None else None,
        "duration_days": settings.days if settings.end_computed and "duration_days" not in given else None,
        "end_time": end_sent if settings.end_computed else None,
        "call_to_action": settings.call_to_action if settings.call_to_action_built else None,
        "page_id": f"{page_id} (the Page whose instagram_business_account is instagram_account_id)" if page_lookup else None,
        "status": "PAUSED for all four objects",
        "names": f"derived from '{ad_name}'",
        **partnership_defaults,
    }
    defaults = {key: value for key, value in defaults.items() if value is not None}
    budget_shown = {
        "level": "campaign" if campaign_level else "ad set",
        "type": "daily" if budget_field == "daily_budget" else "lifetime",
        "parameter": settings.budget_parameter,
        "major_units": settings.budget,
        "sent_minor_units": budget_minor,
    }
    plan: dict[str, Any] = {
        "currency": currency,
        "budget": budget_shown,
        "requests": [
            {"step": "campaign", "method": "POST", "path": f"{account_id}/campaigns", "data": campaign_data},
            {"step": "ad set", "method": "POST", "path": f"{account_id}/adsets", "data": adset_data},
            {"step": "creative", "method": "POST", "path": f"{account_id}/adcreatives", "data": _without_ad_code(creative_data)},
            {"step": "ad", "method": "POST", "path": f"{account_id}/ads", "data": ad_data},
        ],
        "defaults_applied": defaults,
        "schedule": _boost_schedule(settings, end_sent, fixed_when_sent=end_fixed_when_sent, sent=False),
    }
    if end_fixed_when_sent or settings.no_end:
        plan["requests"][1]["end_time_note"] = plan["schedule"]["note"]
    if settings.budget_parameter == "daily_budget":
        plan["daily_budget"] = {"major_units": settings.budget, "sent_minor_units": budget_minor}
    if bid_minor is not None:
        plan["bid_amount"] = {"major_units": settings.bid_amount, "sent_minor_units": bid_minor}
    if page_lookup is not None:
        plan["page_lookup"] = page_lookup
    target = {"account_id": account_id, "instagram_media_id": media_id, "instagram_account_id": instagram_account_id, "page_id": page_id}
    if media_id is None:
        target["partnership_ad_code"] = "<given, not shown>"
    if plan_only:
        return {
            "ok": True,
            "action": "boost_instagram_post",
            "mode": "one_step",
            "plan_only": True,
            "sent": False,
            "target": target,
            "plan": plan,
            "note": "Nothing was created. Call again without plan_only to create these four objects, all paused.",
        }
    created: list[tuple[str, str]] = []
    results: dict[str, Any] = {}
    known_inputs = [*input_objects, ("Page", page_id)]

    async def create(step: str, edge: str, data: dict[str, Any]) -> str:
        try:
            result = await client.create_edge_object(account_id, edge, data=data)
        except (MetaApiError, RateLimitError) as exc:
            exc.message = _boost_created_message(created, step, exc.message, unknown=_outcome_unknown(exc))
            raise
        except Exception as exc:
            if not created:
                raise
            # The request may have reached Meta before this failed.
            raise MetaApiError(
                message=_boost_created_message(created, step, str(exc) or type(exc).__name__, unknown=True),
                mutation_outcome_unknown=True,
            ) from exc
        # A new object is none of the objects this call names or infers (the account, the post, the
        # Instagram account, the Page, any sponsor) and none it already created: an answer naming one
        # of those, or something that is not an id, does not say which object the request made, so
        # nothing later is built on it.
        object_id = created_id(result, known=[known_id for _, known_id in (*known_inputs, *created)])
        if object_id is None:
            # Meta accepted the request and named nothing usable, so an object may exist.
            earlier = known_object_named(result, created)
            given = known_object_named(result, known_inputs)
            if earlier is not None:
                reason = (
                    f"Meta's answer gave the {earlier[0]} {earlier[1]}, created earlier in this call, as the new "
                    f"{step}'s id, so the new {step}'s id is not known."
                )
            elif given is not None:
                reason = (
                    f"Meta's answer gave the {given[0]} {given[1]}, already known in this call, as the new "
                    f"{step}'s id, so the new {step}'s id is not known."
                )
            else:
                reason = created_id_problem(result)
            raise ValidationError(_boost_created_message(created, step, reason, unknown=True))
        created.append((step, object_id))
        results[step] = result
        return object_id

    campaign_id = await create("campaign", "campaigns", campaign_data)
    if end_fixed_when_sent:
        # Fixed here, with no await before the ad set request, so the reads and the campaign
        # create above cannot shorten the run Meta starts when it creates the ad set.
        end_sent = _computed_boost_end(settings.days).isoformat()
        adset_data["end_time"] = end_sent
        if "end_time" in defaults:
            defaults["end_time"] = end_sent
    adset_id = await create("ad set", "adsets", {**adset_data, "campaign_id": campaign_id})
    creative_id = await create("creative", "adcreatives", creative_data)
    ad_id = await create("ad", "ads", {**ad_data, "adset_id": adset_id, "creative": {"creative_id": creative_id}})
    response = creation_response(action="boost_instagram_post", target=target, result=results)
    response.update({
        "mode": "one_step",
        "campaign_id": campaign_id,
        "adset_id": adset_id,
        "creative_id": creative_id,
        "ad_id": ad_id,
        "status": "PAUSED",
        "defaults_applied": defaults,
        "budget": budget_shown,
        "currency": currency,
        "note": "All four objects are paused. Activate the campaign, ad set and ad with set_*_status when ready.",
        "schedule": _boost_schedule(settings, end_sent, fixed_when_sent=end_fixed_when_sent, sent=True),
    })
    if settings.budget_parameter == "daily_budget":
        response["daily_budget"] = plan["daily_budget"]
    if bid_minor is not None:
        response["bid_amount"] = plan["bid_amount"]
    if page_lookup is not None:
        response["page_lookup"] = page_lookup
    return response


_ONE_STEP_ONLY = (
    "daily_budget", "lifetime_budget", "campaign_daily_budget", "campaign_lifetime_budget", "duration_days",
    "targeting", "objective", "destination_type", "promoted_object", "optimization_goal", "billing_event",
    "bid_strategy", "bid_amount", "start_time", "end_time", "special_ad_categories", "buying_type",
)


@mcp_server.tool()
@keeps_call_secrets(SecretArguments(codes=("partnership_ad_code",)))
async def boost_instagram_post(
    account_id: str,
    instagram_media_id: str | None = None,
    instagram_account_id: str | None = None,
    adset_id: str | None = None,
    name: str | None = None,
    call_to_action: dict[str, Any] | None = None,
    validate_only: bool = False,
    page_id: str | None = None,
    daily_budget: StrictCurrencyAmount | None = None,
    duration_days: _WholeNumber | None = None,
    targeting: dict[str, Any] | None = None,
    objective: str | None = None,
    plan_only: bool = False,
    url_tags: str | None = None,
    sponsor_page_id: GraphId | None = None,
    sponsor_instagram_account_id: GraphId | None = None,
    partnership_ad_format: _WholeNumber | None = None,
    destination_type: str | None = None,
    promoted_object: dict[str, Any] | None = None,
    partnership_ad_code: str | None = None,
    optimization_goal: str | None = None,
    billing_event: str | None = None,
    bid_strategy: str | None = None,
    bid_amount: StrictCurrencyAmount | None = None,
    lifetime_budget: StrictCurrencyAmount | None = None,
    campaign_daily_budget: StrictCurrencyAmount | None = None,
    campaign_lifetime_budget: StrictCurrencyAmount | None = None,
    start_time: _TimeInput | None = None,
    end_time: _TimeInput | None = None,
    special_ad_categories: StringList | None = None,
    buying_type: str | None = None,
) -> dict[str, Any]:
    """Boost an existing Instagram post, reel or story. With adset_id: creates a creative from it and a PAUSED ad in that ad set (page_id defaults to the ad set's promoted_object page; validate_only checks the ad with Meta). Without adset_id (one-step): creates a campaign, ad set, creative and ad, all PAUSED, with every default stated; plan_only returns the exact requests and creates nothing; if a later step fails the error names every object already created. One-step needs targeting and exactly one budget, never defaulted, in major units: daily_budget or lifetime_budget on the ad set, or campaign_daily_budget or campaign_lifetime_budget (bid_strategy then goes on the campaign). The run is duration_days (default 6) or end_time, from start_time or creation; times are ISO 8601 with a UTC offset or Unix seconds; end_time 0 with a daily budget (ad set or campaign) means no end date. objective and destination_type: OUTCOME_ENGAGEMENT (default; ON_POST, ON_VIDEO, INSTAGRAM_DIRECT, WHATSAPP, MESSENGER), OUTCOME_AWARENESS, OUTCOME_TRAFFIC (INSTAGRAM_PROFILE default, WEBSITE, the three messaging destinations, PHONE_CALL), OUTCOME_SALES (WEBSITE with promoted_object pixel_id and custom_event_type, or PHONE_CALL), OUTCOME_LEADS (WEBSITE with a pixel, ON_AD instant form, WHATSAPP, PHONE_CALL), OUTCOME_APP_PROMOTION (promoted_object application_id and object_store_url). Messaging destinations get their message button automatically (INSTAGRAM_DIRECT also takes MESSAGE_PAGE with value app_destination INSTAGRAM_DIRECT); WEBSITE and app promotion need call_to_action value.link; ON_AD needs call_to_action value.lead_gen_form_id; PHONE_CALL needs CALL_NOW with a tel: link. optimization_goal, billing_event, bid_strategy (LOWEST_COST_WITHOUT_CAP default, LOWEST_COST_WITH_BID_CAP or COST_CAP with bid_amount), special_ad_categories and buying_type (AUCTION) are checked against Meta's documented combinations. Without page_id, the Page is found from the Instagram account when exactly one of your Pages lists it. Partnership Ad: sponsor_page_id and/or sponsor_instagram_account_id, optional partnership_ad_format 1, 2 or 3; for a creator's post, partnership_ad_code instead of instagram_media_id. Check list_instagram_media boost_eligible first."""
    return await _boost_instagram_post(
            account_id=account_id,
            instagram_media_id=instagram_media_id,
            instagram_account_id=instagram_account_id,
            adset_id=adset_id,
            name=name,
            call_to_action=call_to_action,
            validate_only=validate_only,
            page_id=page_id,
            duration_days=duration_days,
            targeting=targeting,
            objective=objective,
            plan_only=plan_only,
            url_tags=url_tags,
            sponsor_page_id=sponsor_page_id,
            sponsor_instagram_account_id=sponsor_instagram_account_id,
            partnership_ad_format=partnership_ad_format,
            destination_type=destination_type,
            promoted_object=promoted_object,
            partnership_ad_code=partnership_ad_code,
            optimization_goal=optimization_goal,
            billing_event=billing_event,
            bid_strategy=bid_strategy,
            bid_amount=bid_amount,
            budgets={
                "daily_budget": daily_budget,
                "lifetime_budget": lifetime_budget,
                "campaign_daily_budget": campaign_daily_budget,
                "campaign_lifetime_budget": campaign_lifetime_budget,
            },
            start_time=start_time,
            end_time=end_time,
            special_ad_categories=special_ad_categories,
            buying_type=buying_type,
    )


async def _boost_instagram_post(
    *,
    account_id: str,
    instagram_media_id: str | None,
    instagram_account_id: str | None,
    adset_id: str | None,
    name: str | None,
    call_to_action: dict[str, Any] | None,
    validate_only: bool,
    page_id: str | None,
    duration_days: int | None,
    targeting: dict[str, Any] | None,
    objective: str | None,
    plan_only: bool,
    url_tags: str | None,
    sponsor_page_id: str | None,
    sponsor_instagram_account_id: str | None,
    partnership_ad_format: int | None,
    destination_type: str | None,
    promoted_object: dict[str, Any] | None,
    partnership_ad_code: str | None,
    optimization_goal: str | None,
    billing_event: str | None,
    bid_strategy: str | None,
    bid_amount: float | None,
    budgets: dict[str, float | None],
    start_time: Any,
    end_time: Any,
    special_ad_categories: Any,
    buying_type: str | None,
) -> dict[str, Any]:
    """The boost itself; keeps_call_secrets on boost_instagram_post keeps the Partnership Ad code out of its errors and result."""
    ids = {
        "account_id": blank_to_none(account_id),
        "instagram_account_id": blank_to_none(instagram_account_id),
    }
    for field_name, value in ids.items():
        if value is None:
            raise ValidationError(f"{field_name} is required.")
    media_id = blank_to_none(instagram_media_id)
    ad_code = blank_to_none(partnership_ad_code)
    if (media_id is None) == (ad_code is None):
        raise ValidationError(
            "Give exactly one of instagram_media_id or partnership_ad_code: the media id for a post this account can "
            "boost, or the Partnership Ad code a creator issued for their post."
        )
    if ad_code is not None and (len(ad_code) > 512 or any(character.isspace() for character in ad_code)):
        raise ValidationError("partnership_ad_code must be the code exactly as the creator issued it, without spaces.")
    ids["adset_id"] = blank_to_none(adset_id)
    one_step = ids["adset_id"] is None
    if one_step and validate_only:
        raise ValidationError("validate_only needs an existing adset_id; in one-step mode use plan_only to see what would be created.")
    if not one_step:
        values = {
            "duration_days": duration_days, "targeting": targeting, "objective": objective,
            "destination_type": blank_to_none(destination_type) if isinstance(destination_type, str) else destination_type,
            "promoted_object": promoted_object, "optimization_goal": optimization_goal, "billing_event": billing_event,
            "bid_strategy": bid_strategy, "bid_amount": bid_amount, "start_time": start_time, "end_time": end_time,
            "special_ad_categories": special_ad_categories, "buying_type": buying_type, **budgets,
        }
        extra = [label for label in _ONE_STEP_ONLY if values.get(label) is not None]
        if plan_only:
            extra.append("plan_only")
        if extra:
            raise ValidationError(f"{', '.join(extra)} only apply in one-step mode (without adset_id).")
    if call_to_action is not None:
        if not isinstance(call_to_action, dict) or not blank_to_none(str(call_to_action.get("type") or "")):
            raise ValidationError("call_to_action must be an object with a type, for example {\"type\": \"LEARN_MORE\", \"value\": {\"link\": \"https://...\"}}.")
        _ensure_v25_creative_payload(call_to_action)
        _refuse_url_logins(call_to_action, "call_to_action")
    # url_tags is URL parameters added to the ad's links; a login address inside it is refused too.
    _refuse_url_logins(url_tags, "url_tags")
    if promoted_object is not None and not isinstance(promoted_object, dict):
        raise ValidationError("promoted_object must be an object, for example {\"pixel_id\": \"123\", \"custom_event_type\": \"PURCHASE\"}.")
    if partnership_ad_format is not None:
        if partnership_ad_format not in BOOST_PARTNERSHIP_AD_FORMATS:
            raise ValidationError("partnership_ad_format must be 1 (both identities), 2 (first identity only) or 3 (automatic).")
        if not (blank_to_none(sponsor_page_id) or blank_to_none(sponsor_instagram_account_id) or ad_code):
            raise ValidationError("partnership_ad_format needs sponsor_page_id, sponsor_instagram_account_id or partnership_ad_code.")
    if targeting is not None:
        _ensure_v25_creative_payload(targeting)
    resolved_account_id = normalize_account_id(ids["account_id"])
    ad_name = blank_to_none(name) or (f"Instagram post {media_id}" if media_id else "Partnership ad")
    resolved_page_id = blank_to_none(page_id)
    # The objects this call names. A create's answer that gives one of them (or the Page, the ad set
    # or an object created earlier in the call) as its new object's id does not identify the new object.
    input_objects = (
        ("account", resolved_account_id),
        ("Instagram post", media_id),
        ("Instagram account", ids["instagram_account_id"]),
        ("sponsor Page", blank_to_none(sponsor_page_id)),
        ("sponsor Instagram account", blank_to_none(sponsor_instagram_account_id)),
    )

    def creative_for(page: str | None, cta: dict[str, Any] | None = call_to_action) -> tuple[dict[str, Any], dict[str, str]]:
        return _boost_creative_spec(
            page_id=page,
            instagram_account_id=ids["instagram_account_id"],
            media_id=media_id,
            ad_code=ad_code,
            call_to_action=cta,
            url_tags=url_tags,
            sponsor_page_id=sponsor_page_id,
            sponsor_instagram_account_id=sponsor_instagram_account_id,
            partnership_ad_format=partnership_ad_format,
        )

    if one_step:
        settings = _boost_settings(
            objective=objective,
            destination_type=destination_type,
            optimization_goal=optimization_goal,
            billing_event=billing_event,
            bid_strategy=bid_strategy,
            bid_amount=bid_amount,
            budgets=budgets,
            promoted_object=promoted_object,
            call_to_action=call_to_action,
            special_ad_categories=special_ad_categories,
            buying_type=buying_type,
            start_time=start_time,
            end_time=end_time,
            duration_days=duration_days,
            targeting=targeting,
        )
        return await _boost_one_step(
            get_graph_api_client,
            account_id=resolved_account_id,
            media_id=media_id,
            instagram_account_id=ids["instagram_account_id"],
            page_id=resolved_page_id,
            ad_name=ad_name,
            creative_for=creative_for,
            settings=settings,
            plan_only=plan_only,
            input_objects=input_objects,
        )
    client = get_graph_api_client()
    if resolved_page_id is None:
        adset = await client.get_object(ids["adset_id"], fields=["id", "promoted_object"])
        if names_other_object(ids["adset_id"], adset):
            # The answer is about another ad set, so its promoted_object says nothing about this one's Page.
            raise ValidationError(
                f"page_id is required: Meta's read of ad set {ids['adset_id']} answered about a different ad set "
                f"({_graph_id_text(adset.get('id'))}), so the ad set's Page is not known. Nothing was created; pass page_id."
            )
        adset_promoted = adset.get("promoted_object")
        read_page_id = adset_promoted.get("page_id") if isinstance(adset_promoted, dict) else None
        # Absent, readable, or present in a shape that cannot be a Page id: only a readable id is used.
        unreadable = (adset_promoted is not None and not isinstance(adset_promoted, dict)) or (
            read_page_id is not None
            and (isinstance(read_page_id, bool) or not isinstance(read_page_id, (str, int)))
        )
        if unreadable:
            raise ValidationError(
                "page_id is required: Meta returned the ad set's promoted_object in a shape this server could not "
                "read, so its Page is not known. Nothing was created; pass page_id."
            )
        if read_page_id is not None:
            resolved_page_id = blank_to_none(str(read_page_id))
        if resolved_page_id is None:
            raise ValidationError(
                "page_id is required: Meta's Instagram post creative needs the Facebook Page id, "
                "and the ad set's promoted_object has no page_id."
            )
    creative_spec, partnership_defaults = creative_for(resolved_page_id)
    target = {
        "account_id": resolved_account_id,
        "adset_id": ids["adset_id"],
        "instagram_media_id": media_id,
        "instagram_account_id": ids["instagram_account_id"],
        "page_id": resolved_page_id,
    }
    if ad_code is not None:
        target["partnership_ad_code"] = "<given, not shown>"
    if validate_only:
        validation = await client.create_edge_object(
            resolved_account_id,
            "ads",
            data={
                "name": ad_name,
                "adset_id": ids["adset_id"],
                "creative": creative_spec,
                "status": "PAUSED",
                "execution_options": ["validate_only"],
            },
        )
        response = creation_response(
            action="boost_instagram_post",
            target=target,
            result=validation,
            validate_only=True,
        )
        response.update({"creative_id": None, "ad_id": None, "status": "PAUSED"})
        if partnership_defaults:
            response["partnership_defaults_applied"] = partnership_defaults
        return response
    creative = await client.create_edge_object(
        resolved_account_id,
        "adcreatives",
        data={"name": f"{ad_name} creative", **creative_spec},
    )
    # Neither the ad set, the Page nor any object this call names is the new creative: no ad is built on
    # an answer that gives one of them, or something that is not an id, as the creative's id.
    known_objects = [*input_objects, ("ad set", ids["adset_id"]), ("Page", resolved_page_id)]
    creative_id = created_id(creative, known=[known_id for _, known_id in known_objects])
    if creative_id is None:
        # Meta accepted the request and named nothing usable, so a creative may exist.
        named = known_object_named(creative, known_objects)
        if named is not None and named[0] == "ad set":
            raise ValidationError(
                f"Meta accepted the creative request but its answer gave ad set {ids['adset_id']}, given in this "
                "call, as the new creative's id, so the creative's id is not known and no ad was created. A "
                "creative may have been created; look for it in the account before retrying."
            )
        returned = "did not return a creative id" if created_id_missing(creative) else (
            f"its answer gave the {named[0]} {named[1]}, already known in this call, as the new creative's id"
            if named is not None else "returned something that is not an id (not shown) as the creative id"
        )
        raise ValidationError(
            f"Meta accepted the creative request but {returned}, so no ad was created. "
            "A creative may have been created; look for it in the account before retrying."
        )
    try:
        ad = await client.create_edge_object(
            resolved_account_id,
            "ads",
            data={
                "name": ad_name,
                "adset_id": ids["adset_id"],
                "creative": {"creative_id": creative_id},
                "status": "PAUSED",
            },
        )
    except Exception as exc:
        if _outcome_unknown(exc):
            note = (
                f"Creative {creative_id} was created; the ad may have been created too, because Meta gave no clear answer. "
                f"Check the ads in ad set {ids['adset_id']} (list_ads) before retrying, and delete the creative with "
                "delete_creative only if no ad uses it."
            )
        else:
            note = (
                f"Creative {creative_id} was created but the ad was not. "
                "Delete the creative with delete_creative or retry the ad with create_ad."
            )
        wrapped = _with_context(exc, f"{note} Reason:")
        if wrapped is exc:
            raise
        raise wrapped from exc
    known_objects = [("creative", creative_id), *known_objects]
    ad_id = created_id(ad, known=[known_id for _, known_id in known_objects])
    # An answer that names no ad id keeps the result it always had (ad_id None). One that names
    # something that is not an id, or an object this call already knows, does not identify the ad.
    if ad_id is None and not created_id_missing(ad):
        named = known_object_named(ad, known_objects)
        reason = (
            f"its answer gave the {named[0]} {named[1]}, already known in this call, as the new ad's id"
            if named is not None
            else "its answer held something that is not an id (not shown) where the new ad's id belongs"
        )
        raise ValidationError(
            f"Creative {creative_id} was created and Meta accepted the ad request, but {reason}, so the ad's id is "
            f"not known; the ad may have been created. Check the ads in ad set {ids['adset_id']} (list_ads) before "
            "retrying, and delete the creative with delete_creative only if no ad uses it."
        )
    response = creation_response(
        action="boost_instagram_post",
        target=target,
        result={"creative": creative, "ad": ad},
    )
    response.update({"creative_id": creative_id, "ad_id": ad_id, "status": "PAUSED"})
    if partnership_defaults:
        response["partnership_defaults_applied"] = partnership_defaults
    return response
