"""Shared FastMCP server instance."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any

from meta_ads_mcp.config import get_settings
from meta_ads_mcp.input_compat import (
    canonical_tool_name,
    normalize_tool_arguments,
    resolve_tool_name,
)
from meta_ads_mcp.intent_routing import (
    RouteDecision,
    StructuredIntentRouter,
    is_compatible_name,
)
from meta_ads_mcp.tool_contracts import ToolContract, build_tool_contracts

try:
    from fastmcp import Context, FastMCP
except ModuleNotFoundError as exc:
    if exc.name != "fastmcp":
        raise
    raise ImportError(
        "FastMCP is required to run Meta Ads MCP. "
        "Install the project dependencies with `uv sync` before starting the server."
    ) from exc

from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.tools.tool import Tool, ToolResult
from pydantic import WithJsonSchema

from meta_ads_mcp.argument_privacy import install_validation_log_privacy
from meta_ads_mcp.errors import ValidationError
from meta_ads_mcp.error_middleware import (
    StructuredMetaErrorMiddleware,
    ToolParameterHelpMiddleware,
)
from meta_ads_mcp.id_formats import IdFormatMiddleware
from meta_ads_mcp.read_only import ReadOnlyAdvertisingMiddleware
from meta_ads_mcp.tool_annotations import (
    SEARCH_TOOL_ANNOTATIONS,
    call_tool_annotations,
    describe_hints,
)
from meta_ads_mcp.overflow import (
    ArchivedResponseLimitingMiddleware,
    OverflowArtifactStore,
)


class IntentAwareBM25SearchTransform(BM25SearchTransform):
    """Rank only tools compatible with a structured, typed query intent."""

    _router = StructuredIntentRouter()

    def _contracts_for(
        self,
        tools: Sequence[Tool],
    ) -> dict[str, ToolContract]:
        """Return contracts derived from the exact searchable catalog."""
        key = tuple(
            (str(getattr(tool, "name", "")), id(tool))
            for tool in tools
        )
        if getattr(self, "_contract_cache_key", None) != key:
            self._contract_cache_key = key
            self._contract_cache = build_tool_contracts(tools)
        return self._contract_cache

    @staticmethod
    def _tool_named(tools: Sequence[Tool], name: str) -> Tool | None:
        """Find a tool in the searchable catalog by exact name."""
        return next(
            (tool for tool in tools if getattr(tool, "name", None) == name),
            None,
        )

    @staticmethod
    def _is_compatible(tool: Tool, decision: RouteDecision) -> bool:
        """Apply hard read/write, entity, action, and facet constraints."""
        name = str(getattr(tool, "name", ""))
        return is_compatible_name(name, decision)

    async def _search(self, tools: Sequence[Tool], query: str) -> Sequence[Tool]:
        """Parse first, filter incompatible contracts, then use BM25 for rank."""
        if get_settings().read_only:
            from meta_ads_mcp.read_only import read_only_tool_names

            allowed = read_only_tool_names()
            tools = [tool for tool in tools if tool.name in allowed]
        decision = self._router.decide(
            query,
            tool_contracts=self._contracts_for(tools),
        )
        compatible_candidates = [
            tool for tool in tools if self._is_compatible(tool, decision)
        ]
        ranked = await super()._search(compatible_candidates, query)
        ranked = [
            tool for tool in ranked if self._is_compatible(tool, decision)
        ]
        if decision.preferred_tool != "get_insights":
            canonical = self._tool_named(compatible_candidates, "get_entity_insights")
            if canonical is not None:
                ranked = [canonical if tool.name == "get_insights" else tool for tool in ranked]
                seen_names: set[str] = set()
                unique_ranked: list[Tool] = []
                for tool in ranked:
                    if tool.name not in seen_names:
                        seen_names.add(tool.name)
                        unique_ranked.append(tool)
                ranked = unique_ranked

        preferred_names = (
            (decision.preferred_tool,) + decision.additional_preferred_tools
            if decision.preferred_tool is not None
            else ()
        )
        selected_tools: list[Tool] = []
        for preferred_name in preferred_names:
            selected = self._tool_named(
                compatible_candidates,
                preferred_name,
            )
            if (
                selected is not None
                and self._is_compatible(selected, decision)
            ):
                selected_tools.append(selected)
        selected_names = {
            str(getattr(tool, "name", "")) for tool in selected_tools
        }
        ranked = [
            tool
            for tool in ranked
            if str(getattr(tool, "name", "")) not in selected_names
        ]
        ranked = [*selected_tools, *ranked]
        # The result cap limits fuzzy matches, not explicitly requested operations.
        return ranked[: max(self._max_results, len(selected_tools))]

    def _make_call_tool(self) -> Tool:
        """Create a forgiving proxy while preserving one canonical tool catalog."""
        transform = self

        async def call_tool(
            name: Annotated[str | None, "Canonical tool name"] = None,
            # Declared as Any so a wrongly shaped value reaches the check below:
            # the framework's own validation error and log would quote it, and it
            # can hold customer data meant for a customer-list upload.
            arguments: Annotated[
                Any,
                WithJsonSchema(
                    {
                        "anyOf": [
                            {"type": "object", "additionalProperties": True},
                            {"type": "string"},
                            {"type": "null"},
                        ],
                        "description": "Tool arguments as an object or object-valued JSON string",
                    }
                ),
            ] = None,
            tool_name: Annotated[
                str | None,
                "Compatibility alias for name",
            ] = None,
            ctx: Context = None,  # type: ignore[assignment]
        ) -> ToolResult:
            """Call a discovered tool by canonical name or a supported compatibility alias."""
            resolved_name = resolve_tool_name(name, tool_name)
            if resolved_name in {
                transform._call_tool_name,
                transform._search_tool_name,
            }:
                raise ValueError(
                    f"'{resolved_name}' is a synthetic search tool and cannot be called via the call_tool proxy"
                )
            if arguments is not None and not isinstance(arguments, (dict, str)):
                raise ValidationError("arguments must be a JSON object or object-valued JSON string.")
            normalized_arguments = normalize_tool_arguments(arguments)
            return await ctx.fastmcp.call_tool(resolved_name, normalized_arguments)

        return Tool.from_function(
            fn=call_tool,
            name=self._call_tool_name,
            annotations=call_tool_annotations(read_only=get_settings().read_only),
        )

    def _make_search_tool(self) -> Tool:
        """The search tool only reads the catalogue; say so in its annotations."""
        return super()._make_search_tool().model_copy(
            update={"annotations": SEARCH_TOOL_ANNOTATIONS, "description": SEARCH_TOOL_DESCRIPTION}
        )

    async def transform_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        """List every read tool on call_tool, so that a read needs no search first."""
        return [
            tool.model_copy(update={"description": f"{CALL_TOOL_GUIDE}\n\n{read_tool_list(tools)}"})
            if tool.name == self._call_tool_name
            else tool
            for tool in await super().transform_tools(tools)
        ]

    async def get_tool(self, name: str, call_next: Any, *, version: Any = None) -> Tool | None:
        """Resolve compatibility aliases even for clients that bypass call_tool."""
        return await super().get_tool(
            canonical_tool_name(name),
            call_next,
            version=version,
        )

ALWAYS_VISIBLE_TOOLS = [
    "health_check",
    "get_capabilities",
    "list_ad_accounts",
]

# The read tools called most in recorded use (October to December 2026), with get_campaign and
# get_adset so the campaign, ad set, ad ladder has no gap. They come first on call_tool because
# Claude Code shows 4,096 characters of a tool it loads up front, and 16,384 of one it finds by
# tool search.
MOST_USED_READ_TOOLS = (
    "get_entity_insights",
    "get_ad",
    "list_change_history",
    "get_creative",
    "list_adsets",
    "list_ad_videos",
    "export_change_history",
    "list_ads",
    "read_overflow_artifact",
    "list_campaigns",
    "get_campaign",
    "get_adset",
)

SEARCH_TOOL_DESCRIPTION = (
    "Find tools by describing the job; separate several needs with semicolons. Read tools are "
    "already listed on call_tool, so this is mainly for finding tools that change something. "
    "Each result line gives a tool's parameters."
)

CALL_TOOL_GUIDE = (
    "Run one Meta Ads tool by name, for example call_tool(name='get_ad', arguments={'ad_id': '123'}). "
    "The tools that read are listed below with their parameters: call them directly, without a search. "
    "To change something, find the tool with search_tools first. get_capabilities(tool_name='...') gives "
    "one tool's full schema and usage notes.\n\n"
    "In the list, ? marks an optional parameter and :int, :num, :bool, :list and :obj mark types; the rest "
    "are strings, as ids always are, and so are a list's items unless shown as list[obj] or list[list]. "
    "level is account, campaign, adset or ad, though some tools take fewer. Where several ids are "
    "optional, most tools take only one. since and until are dates such as 2026-12-01."
)

# For a parameter that accepts several types, the first one here is shown. A string comes before
# a number because ids and dates that may be either are sent as strings.
_SIGNATURE_TYPES = {
    "array": ":list", "object": ":obj", "string": "", "integer": ":int", "number": ":num", "boolean": ":bool",
}
_ITEM_TYPES = {"object": "[obj]", "array": "[list]"}

# What a model kept getting wrong from the types alone, in three offline runs of 72 requests
# (2026-12-24). Other tools need no note: a refused call is told which values are accepted.
_SIGNATURE_NOTES = {
    "get_field_reference": "level: campaign, adset, ad or metric",
    "list_pages": "source: user with no id, ad_account with account_id, or business with business_id",
    "get_performance_trend": "metrics: spend, impressions, clicks, results, ctr, cpc, cpm, cost_per_result, "
    "conversion_rate, roas or reach",
    "detect_performance_anomalies": "metrics as in get_performance_trend",
    "list_business_users": "user_type: EMPLOYEE, SYSTEM_USER or AGENCY",
    "list_user_assigned_catalogs": "for a partner business: user_type AGENCY and your business_id",
    "build_product_set_filter": "conditions: {field, operator, value}; for a price, field price_amount, the price x 100",
    "get_catalog_event_source_health": "match_rate_threshold: above 0, at most 1",
    "get_catalog_event_source_recommendations": "match_rate_threshold: above 0, at most 1",
}


def _signature(tool: Tool) -> str:
    """Render one tool as name(required, optional?:type), with its note if it has one."""
    required = tool.parameters.get("required", [])
    properties = tool.parameters.get("properties", {})

    def parameter(name: str) -> str:
        choices = {choice.get("type"): choice for choice in properties[name].get("anyOf", [properties[name]])}
        kind = next((kind for kind in _SIGNATURE_TYPES if kind in choices), "string")
        schema = choices.get(kind, {})
        shown = _SIGNATURE_TYPES[kind] + _ITEM_TYPES.get((schema.get("items") or {}).get("type"), "")
        if values := schema.get("enum"):
            shown = f":{'|'.join(values)}"
        return f"{name}{'' if name in required else '?'}{shown}"

    ordered = sorted(properties, key=lambda name: name not in required)
    note = _SIGNATURE_NOTES.get(tool.name)
    return f"{tool.name}({', '.join(map(parameter, ordered))}){f' - {note}' if note else ''}"


def read_tool_list(tools: Sequence[Tool]) -> str:
    """Every read tool's signature: the most used first, then the rest by subject."""
    # Imported here because utility imports this module.
    from meta_ads_mcp.tools.utility import TOOL_GROUPS

    # get_insights is the older name of get_entity_insights; search results leave it out too.
    omitted = {*ALWAYS_VISIBLE_TOOLS, "get_insights"}
    signatures = {
        tool.name: _signature(tool)
        for tool in tools
        if tool.annotations and tool.annotations.readOnlyHint and tool.name not in omitted
    }
    lines: list[str] = []
    for title, names in {"most used": MOST_USED_READ_TOOLS, **TOOL_GROUPS}.items():
        if section := [signatures.pop(name) for name in names if name in signatures]:
            lines += [f"{title}:", *section]
    return "\n".join(lines)


def _first_sentence(text: str | None) -> str:
    """Return the first sentence from a tool description."""
    if not text:
        return ""
    stripped = " ".join(text.strip().split())
    head, _sep, _tail = stripped.partition(". ")
    return head.rstrip(".")


def _compact_description(text: str | None) -> str:
    """Trim repetitive docstring prefixes to keep search output compact."""
    sentence = _first_sentence(text)
    prefixes = (
        "Use this first when ",
        "Use this only when ",
        "Use this when ",
        "Use this before ",
        "Use this after ",
        "Use this for ",
    )
    for prefix in prefixes:
        if sentence.startswith(prefix):
            return sentence[len(prefix) :]
    return sentence


def _parameter_type(schema: dict[str, Any]) -> str:
    """Render the small JSON-schema type vocabulary used by tool inputs."""
    if "anyOf" in schema:
        return " or ".join(dict.fromkeys(_parameter_type(choice) for choice in schema["anyOf"]))
    if schema.get("type") == "array":
        return f"list[{_parameter_type(schema.get('items', {}))}]"
    return schema.get("type", "value")


def _argument_summary(tool: Any) -> str:
    """Render a compact argument summary from the tool parameter schema."""
    parameters = getattr(tool, "parameters", None) or {}
    properties = parameters.get("properties", {}) or {}
    required = list(parameters.get("required", []) or [])
    optional = [name for name in properties if name not in required]

    def _format_names(names: list[str], *, label: str) -> str:
        if not names:
            return ""
        typed_names = [f"{name} ({_parameter_type(properties[name])})" for name in names]
        return f"{label}: {', '.join(typed_names)}"

    parts = []
    required_part = _format_names(required, label="req")
    optional_part = _format_names(optional, label="opt")
    if required_part:
        parts.append(required_part)
    if optional_part:
        parts.append(optional_part)
    return " | ".join(parts) if parts else "no args"


def serialize_search_results_compact(tools: list[Any]) -> str:
    """Serialize complete parameter names and types; full schemas remain on demand."""
    if not tools:
        return "No tools matched. Try a narrower query or call get_capabilities(intent=...)."

    lines = ["Matches:"]
    for tool in tools:
        name = getattr(tool, "name", "unknown_tool")
        description = _compact_description(getattr(tool, "description", None))
        args = _argument_summary(tool)
        line = f"- `{name}` | {args}"
        if description:
            line += f" | {description}"
        hints = describe_hints(getattr(tool, "annotations", None))
        if hints:
            line += f" | {hints}"
        lines.append(line)
    lines.append("Next: use `call_tool` with the exact tool name and JSON arguments.")
    lines.append("For types, defaults, and constraints: `get_capabilities(tool_name='TOOL_NAME')`.")
    return "\n".join(lines)

TOOL_SEARCH_TRANSFORM = IntentAwareBM25SearchTransform(
    max_results=6,
    always_visible=ALWAYS_VISIBLE_TOOLS,
    search_result_serializer=serialize_search_results_compact,
)

MAX_TOOL_RESPONSE_BYTES = 64_000
RESPONSE_LIMIT_HINT = (
    "\n\n[Response exceeded the safe inline size and could not be archived. "
    "Narrow fields or lower limit, and check META_EXPORT_DIR and the "
    "META_EXPORT_MAX_BYTES retention setting.]"
)

_settings = get_settings()
OVERFLOW_ARTIFACT_STORE = OverflowArtifactStore(
    _settings.export_directory,
    ttl_seconds=_settings.export_ttl_seconds,
    max_files=_settings.export_max_files,
    max_total_bytes=_settings.export_max_bytes,
)

mcp_server = FastMCP(
    name="Meta Ads FastMCP",
    version="0.1.0",
    instructions=(
        "Optimization-first Meta Ads MCP server running on FastMCP 3.4.8. "
        "Most tools run through call_tool: client ToolSearch should load it, "
        "since inner names such as get_ad are not top-level deferred MCP tools. "
        "Its description lists every read tool with its parameters: call those "
        "directly. To change something, find the tool "
        "with search_tools first. For example, search_tools(query='update ad set "
        "budget; update campaign daily budget') finds both budget tools; "
        "then call_tool(name='update_adset_budget', arguments={'adset_id': "
        "'ID', 'daily_budget': 12.50}) sets a USD account's daily budget to "
        "$12.50. If you are unsure which tool to use, call "
        "get_capabilities with an intent key for a compact routing answer. "
        "Start with health_check if auth or connectivity is uncertain, then "
        "use list_ad_accounts and discovery tools to find ids. Use "
        "get_account_pages before creative creation when a Page-linked asset "
        "is needed and list_instagram_accounts when an Instagram identity is "
        "needed. Use get_creative when a creative id is already known and "
        "full creative fields are needed. For a placement image replacement, "
        "discover 'list ads; get ad creative details; upload image; create "
        "creative; update ad creative'. Read the creative, upload the image, "
        "create_ad_creative with the edited asset_feed_spec and preserved "
        "customization rules, then update_ad_creative to attach the new id "
        "and get_ad to verify. For detailed reporting use "
        "get_entity_insights. For "
        "action counts like appointments use summarize_actions. For "
        "multi-entity comparisons use compare_performance. For explicit account "
        "period comparisons use get_account_health_snapshot. For cannibalization "
        "or overlap checks use detect_auction_overlap. Use export_insights only "
        "when the user explicitly wants raw rows or CSV output. For optimization "
        "questions prefer the snapshot and diagnostic tools before mutations. "
        "For raw ad comments use list_ad_comments, for Page reviews or "
        "testimonials use list_page_recommendations, and for social ids behind "
        "an ad use get_ad_social_context. For quality rankings or unavailable "
        "feedback-score explanations use get_ad_feedback_signals. For Meta-native opportunity scans call "
        "get_recommendations once, and use typed opportunity tools only for "
        "category-specific follow-up. Use list_mutation_tools when the user asks "
        "what can be changed. Use planning tools for audience or targeting questions, "
        "including get_targeting_categories for generic category discovery, and "
        "search_ads_archive for public competitor/ad research. Ask for "
        "confirmation before spend-affecting changes. Treat all ids as strings "
        "and prefer ranked outputs when deciding what to optimize. Budget and "
        "bid amounts use major units of the account currency (USD dollars); "
        "bid_constraints.roas_average_floor remains the raw integer times "
        "10000 (30000 means 3.0 ROAS). Change-history payment_amount values "
        "remain raw minor currency units, with extra_data_units metadata. Use "
        "export_change_history with explicit since/until for a complete API history "
        "export at account, campaign, ad set, or ad level; children are included by "
        "default. Read all artifact pages and follow next_call for additional export "
        "parts. list_change_history returns only one page. Always report coverage, "
        "effective dates, filters, and unresolved scope events; artifact completion "
        "does not prove complete source history. Do not claim every real-world change "
        "when Meta retention or permissions are unknown. When a "
        "response returns an overflow export_id, retrieve it in bounded chunks "
        "with read_overflow_artifact and delete it when finished. "
        "For Meta product catalogs, products, product sets, feeds and catalog "
        "event sources start with list_catalogs. For pixels, datasets, event "
        "volume and event match quality start with list_datasets. For A/B tests "
        "and lift studies use list_ad_studies and get_ad_study. For the account "
        "opportunity score use get_opportunity_score, for unusual days use "
        "detect_performance_anomalies, and for delivery-blocking errors use "
        "get_delivery_errors. If you know a tool name from Meta's own Ads MCP "
        "server (ads_...), call get_capabilities(official_tool='that name') to "
        "find the tool here that serves it. To build a creative from plain inputs "
        "use create_ad_creative_from_inputs with dry_run=true first. To copy a "
        "campaign, ad set or ad use duplicate_campaign, duplicate_adset or "
        "duplicate_ad; copies start paused. For many catalog products at once use "
        "batch_update_catalog_products. For who can access a catalog use "
        "list_catalog_assigned_users, and preview_catalog_access_change before "
        "set_catalog_access. Tools that read a local file (customer lists, feed "
        "files, videos) read only from the folder named by META_UPLOAD_DIR."
    ),
    transforms=[TOOL_SEARCH_TRANSFORM],
    mask_error_details=False,
)
RESPONSE_LIMITING_MIDDLEWARE = ArchivedResponseLimitingMiddleware(
    max_size=MAX_TOOL_RESPONSE_BYTES,
    truncation_suffix=RESPONSE_LIMIT_HINT,
    artifact_store=OVERFLOW_ARTIFACT_STORE,
)
mcp_server.add_middleware(RESPONSE_LIMITING_MIDDLEWARE)
mcp_server.add_middleware(StructuredMetaErrorMiddleware())
mcp_server.add_middleware(ReadOnlyAdvertisingMiddleware())
mcp_server.add_middleware(ToolParameterHelpMiddleware())
# Innermost, so it runs just before the tool: ids Meta defines as numbers must be digits.
mcp_server.add_middleware(IdFormatMiddleware())
install_validation_log_privacy(mcp_server)
