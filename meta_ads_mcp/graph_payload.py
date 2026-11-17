"""Safe construction of Graph API mutation payloads."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from meta_ads_mcp.errors import ValidationError

RESERVED_GRAPH_PARAMS = {"access_token", "execution_options"}
# Options of this server's tools, not fields Meta reads. Inside params they would be sent
# on as fields and the change would be real, so they are refused there.
TOOL_OPTIONS = {"dry_run", "validate_only"}
OMIT = object()


def merge_graph_payload(
    typed_fields: Mapping[str, Any],
    extra_fields: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge extension fields without bypassing the tool's typed contract."""
    merged = {
        key: value
        for key, value in typed_fields.items()
        if value is not OMIT
    }
    if not extra_fields:
        return merged

    reserved = sorted(RESERVED_GRAPH_PARAMS.intersection(extra_fields))
    if reserved:
        raise ValidationError(
            f"params cannot contain transport-managed fields: {', '.join(reserved)}."
        )

    misplaced = sorted(
        key for key in extra_fields if isinstance(key, str) and key.strip().lower() in TOOL_OPTIONS
    )
    if misplaced:
        raise ValidationError(
            f"params cannot contain {', '.join(misplaced)}: it is an option of the tool, not a field Meta "
            "reads. Pass it as the tool's own argument where the tool has it. Nothing was sent."
        )

    conflicts = sorted(set(typed_fields).intersection(extra_fields))
    if conflicts:
        raise ValidationError(
            "params cannot override typed fields or supply omitted tool-managed fields: "
            f"{', '.join(conflicts)}. Use the named tool parameters instead."
        )

    for key, value in extra_fields.items():
        merged.setdefault(key, value)
    return merged


def add_validate_only(payload: dict[str, Any], *, validate_only: bool) -> None:
    """Own Meta's validation control field, omitting it from ordinary calls."""
    payload["execution_options"] = ["validate_only"] if validate_only else OMIT
