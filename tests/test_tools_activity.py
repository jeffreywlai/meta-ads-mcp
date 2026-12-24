"""Activity/change-history tool tests."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from meta_ads_mcp.config import reload_settings
from meta_ads_mcp.errors import NotFoundError, ValidationError
from meta_ads_mcp.tools import activity


class FakeActivityClient:
    """Simple fake API client for activity tests."""

    def __init__(self, object_account_id: str = "20141913") -> None:
        self.calls: list[dict[str, object]] = []
        self.object_calls: list[dict[str, object]] = []
        self.object_account_id = object_account_id

    async def get_object(self, object_id: str, *, fields=None, params=None):
        self.object_calls.append({"object_id": object_id, "fields": fields, "params": params})
        return {"id": object_id, "account_id": self.object_account_id}

    async def list_objects(self, parent_id: str, edge: str, *, fields=None, params=None, retry_timeouts=True):
        self.calls.append(
            {
                "parent_id": parent_id,
                "edge": edge,
                "fields": fields,
                "params": params,
            }
        )
        return {
            "data": [
                {
                    "actor_id": "user_123",
                    "actor_name": "Test User",
                    "application_name": "Meta Ads Manager",
                    "event_time": params["since"],
                    "event_type": "update_campaign_budget",
                    "extra_data": '{"old_value":"50","new_value":"75"}',
                    "object_id": params.get("oid", "cmp_123"),
                    "object_name": "Campaign 123",
                    "object_type": "campaign",
                    "translated_event_type": "Updated campaign budget",
                }
            ],
            "paging": {"cursors": {"after": "after_1"}},
        }


def _history_from(monkeypatch: pytest.MonkeyPatch, answer, tool: str = "list_change_history") -> dict:
    """Run a history tool against a fake transport, through the real client and its retries."""
    from meta_ads_mcp import graph_api

    async def run() -> dict:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            monkeypatch.setattr(graph_api.GraphAPIClient, "_get_shared_client", lambda self, base_url=None: http)
            return await getattr(activity, tool)(account_id="123", since="2026-10-01", until="2026-10-28")

    return asyncio.run(run())


@pytest.mark.parametrize("tool", ["list_change_history", "export_change_history"])
def test_a_history_page_that_times_out_is_requested_once(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    monkeypatch.setenv("META_REQUEST_TIMEOUT", "0.05")
    monkeypatch.setenv("META_MAX_RETRIES", "2")
    reload_settings()
    requests: list[str] = []

    async def stall(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        await asyncio.sleep(5)
        return httpx.Response(200, json={"data": []})

    with pytest.raises(ValidationError, match="shorter date window, such as seven days"):
        _history_from(monkeypatch, stall, tool)
    assert len(requests) == 1


def test_a_history_page_is_requested_again_after_a_server_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a timeout ends a page early: the wait Meta asks for may outlast one request's timeout."""
    monkeypatch.setenv("META_REQUEST_TIMEOUT", "1")
    monkeypatch.setenv("META_MAX_RETRIES", "1")
    reload_settings()
    answers = [
        httpx.Response(500, headers={"Retry-After": "2"}, json={"error": {"message": "temporary", "code": 2}}),
        httpx.Response(200, json={"data": []}),
    ]

    async def answer(request: httpx.Request) -> httpx.Response:
        return answers.pop(0)

    assert _history_from(monkeypatch, answer)["items"] == []
    assert answers == []


def test_list_change_history_defaults_to_configured_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("META_DEFAULT_ACCOUNT_ID", "123")
    reload_settings()
    client = FakeActivityClient(object_account_id="123")
    monkeypatch.setattr(activity, "get_graph_api_client", lambda: client)

    result = asyncio.run(activity.list_change_history(limit=25))

    assert client.calls == [
        {
            "parent_id": "act_123",
            "edge": "activities",
            "fields": activity.DEFAULT_ACTIVITY_FIELDS,
            "params": {"limit": 25, "since": result["coverage"]["window"]["since"], "until": result["coverage"]["window"]["until"]},
        }
    ]
    assert result["scope"] == {"level": "account", "object_id": "act_123", "account_id": "act_123"}
    assert result["items"][0]["extra_data_parsed"] == {"old_value": "50", "new_value": "75"}
    assert "seven-day" in result["summary"]["default_window"]
    assert result["coverage"]["window"]["defaulted_since"] is True


def test_list_change_history_routes_campaign_scope_through_account_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeActivityClient(object_account_id="123")
    monkeypatch.setattr(activity, "get_graph_api_client", lambda: client)

    result = asyncio.run(
        activity.list_change_history(
            account_id="123",
            campaign_id="cmp_123",
            since="2026-06-01",
            until="2026-06-07",
            category="ad_set",
            business_id="biz_123",
            uid=987654321,
            fields=["event_time", "event_type", "object_id"],
            after="cursor_1",
        )
    )

    assert client.calls[0] == {
        "parent_id": "act_123",
        "edge": "activities",
        "fields": ["event_time", "event_type", "object_id", "object_type"],
        "params": {
            "limit": 50,
            "after": "cursor_1",
            "since": "2026-06-01T00:00:00+00:00",
            "until": "2026-06-08T00:00:00+00:00",
            "category": "AD_SET",
            "business_id": "biz_123",
            "uid": 987654321,
            "oid": "cmp_123",
        },
    }
    assert client.object_calls == [
        {"object_id": "cmp_123", "fields": ["account_id"], "params": None}
    ]
    assert result["scope"] == {"level": "campaign", "object_id": "cmp_123", "account_id": "act_123"}
    assert result["summary"]["date_window"] == {"since": "2026-06-01", "until": "2026-06-07"}
    assert result["summary"]["uid"] == 987654321
    assert result["summary"]["object_filter_id"] == "cmp_123"


def test_list_change_history_uses_default_account_for_scoped_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("META_DEFAULT_ACCOUNT_ID", "456")
    reload_settings()
    client = FakeActivityClient(object_account_id="456")
    monkeypatch.setattr(activity, "get_graph_api_client", lambda: client)

    result = asyncio.run(activity.list_change_history(level="adset", object_id="adset_123"))

    assert client.calls[0]["parent_id"] == "act_456"
    assert client.calls[0]["params"]["oid"] == "adset_123"
    assert client.calls[0]["params"]["limit"] == 50
    assert result["scope"] == {"level": "adset", "object_id": "adset_123", "account_id": "act_456"}
    assert client.object_calls == [
        {"object_id": "adset_123", "fields": ["account_id"], "params": None}
    ]


def test_list_change_history_derives_account_from_scoped_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("META_DEFAULT_ACCOUNT_ID", raising=False)
    reload_settings()
    client = FakeActivityClient()
    monkeypatch.setattr(activity, "get_graph_api_client", lambda: client)

    result = asyncio.run(activity.list_change_history(level="campaign", object_id="cmp_123"))

    assert client.object_calls == [
        {"object_id": "cmp_123", "fields": ["account_id"], "params": None}
    ]
    assert client.calls[0]["parent_id"] == "act_20141913"
    assert client.calls[0]["params"]["oid"] == "cmp_123"
    assert client.calls[0]["params"]["limit"] == 50
    assert result["scope"] == {
        "level": "campaign",
        "object_id": "cmp_123",
        "account_id": "act_20141913",
    }


def test_list_change_history_explains_failed_account_derivation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("META_DEFAULT_ACCOUNT_ID", raising=False)
    reload_settings()

    class MissingAccountClient(FakeActivityClient):
        async def get_object(self, object_id: str, *, fields=None, params=None):
            return {"id": object_id}

    monkeypatch.setattr(activity, "get_graph_api_client", lambda: MissingAccountClient())

    with pytest.raises(ValidationError, match="could not be derived"):
        asyncio.run(activity.list_change_history(ad_id="ad_123"))


@pytest.mark.parametrize(
    "lookup_error",
    [
        NotFoundError("object is unavailable"),
        httpx.ReadTimeout("ownership lookup timed out"),
    ],
)
def test_list_change_history_explains_account_lookup_failure_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
    lookup_error: Exception,
) -> None:
    monkeypatch.delenv("META_DEFAULT_ACCOUNT_ID", raising=False)
    reload_settings()

    class FailedOwnershipClient(FakeActivityClient):
        async def get_object(self, object_id: str, *, fields=None, params=None):
            raise lookup_error

    monkeypatch.setattr(
        activity,
        "get_graph_api_client",
        lambda: FailedOwnershipClient(),
    )

    with pytest.raises(
        ValidationError,
        match="could not be derived.*Pass account_id explicitly",
    ) as exc_info:
        asyncio.run(
            activity.list_change_history(
                level="campaign",
                object_id="cmp_123",
            )
        )

    assert exc_info.value.__cause__ is lookup_error
    assert str(lookup_error) in str(exc_info.value)


def test_list_change_history_rejects_mismatched_object_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeActivityClient(object_account_id="222")
    monkeypatch.setattr(activity, "get_graph_api_client", lambda: client)

    with pytest.raises(ValidationError, match="belongs to account 'act_222'"):
        asyncio.run(
            activity.list_change_history(
                account_id="111",
                campaign_id="cmp_123",
            )
        )

    assert client.object_calls == [
        {"object_id": "cmp_123", "fields": ["account_id"], "params": None}
    ]


def test_list_change_history_uses_supplied_account_when_ownership_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class UnavailableOwnershipClient(FakeActivityClient):
        async def get_object(self, object_id: str, *, fields=None, params=None):
            self.object_calls.append(
                {"object_id": object_id, "fields": fields, "params": params}
            )
            if object_id == "missing_account_field":
                return {"id": object_id}
            raise NotFoundError("object is unavailable")

    client = UnavailableOwnershipClient()
    monkeypatch.setattr(activity, "get_graph_api_client", lambda: client)

    missing_field = asyncio.run(
        activity.list_change_history(
            account_id="111",
            campaign_id="missing_account_field",
        )
    )
    inaccessible = asyncio.run(
        activity.list_change_history(
            account_id="111",
            campaign_id="inaccessible",
        )
    )

    assert missing_field["scope"]["account_id"] == "act_111"
    assert inaccessible["scope"]["account_id"] == "act_111"
    assert [call["parent_id"] for call in client.calls] == ["act_111", "act_111"]


def test_list_change_history_uses_supplied_account_on_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TimedOutOwnershipClient(FakeActivityClient):
        async def get_object(self, object_id: str, *, fields=None, params=None):
            raise httpx.ReadTimeout("ownership lookup timed out")

    client = TimedOutOwnershipClient()
    monkeypatch.setattr(activity, "get_graph_api_client", lambda: client)

    result = asyncio.run(
        activity.list_change_history(
            account_id="111",
            campaign_id="cmp_123",
        )
    )

    assert result["scope"]["account_id"] == "act_111"
    assert client.calls[0]["parent_id"] == "act_111"


def test_list_change_history_rejects_conflicting_scopes() -> None:
    with pytest.raises(ValidationError):
        asyncio.run(activity.list_change_history(campaign_id="cmp_123", ad_id="ad_123"))


def test_list_change_history_rejects_conflicting_level_alias() -> None:
    with pytest.raises(ValidationError):
        asyncio.run(activity.list_change_history(level="ad", campaign_id="cmp_123"))


def test_list_change_history_requires_level_with_generic_object_id() -> None:
    with pytest.raises(ValidationError):
        asyncio.run(activity.list_change_history(object_id="cmp_123"))


def test_unresolvable_validated_scope_uses_validation_error(monkeypatch) -> None:
    monkeypatch.setattr(activity, "validate_activity_scope_arguments", lambda **_: SimpleNamespace(
        level="campaign", object_id=None, account_id=None, object_alias=None,
    ))
    client = FakeActivityClient()
    with pytest.raises(ValidationError, match="activity scope could not be resolved"):
        asyncio.run(activity._resolve_scope(
            level="campaign", object_id=None, account_id=None, campaign_id=None,
            adset_id=None, ad_id=None, client=client,
        ))
    assert client.calls == []
    assert client.object_calls == []


def test_activity_payment_amount_units_preserve_raw_payload(monkeypatch) -> None:
    detail = {
        "type": "composite_data",
        "old_value": {"type": "payment_amount", "currency": "USD", "old_value": 5000},
        "new_value": {"type": "payment_amount", "currency": "USD", "new_value": 7500, "additional_value": "Per day"},
    }
    raw = json.dumps(detail)

    class PaymentActivityClient(FakeActivityClient):
        async def list_objects(self, *args, **kwargs):
            return {"data": [{"id": "activity_1", "extra_data": raw}]}

    monkeypatch.setattr(activity, "get_graph_api_client", lambda: PaymentActivityClient())

    result = asyncio.run(activity.list_change_history(account_id="123"))

    item = result["items"][0]
    assert item["extra_data"] == raw
    assert item["extra_data_parsed"] == detail
    assert item["extra_data_units"] == [
        {"path": "/extra_data_parsed/old_value", "currency": "USD", "unit": "minor_currency_units", "major_unit_divisor": 100},
        {"path": "/extra_data_parsed/new_value", "currency": "USD", "unit": "minor_currency_units", "major_unit_divisor": 100},
    ]


def test_activity_unit_metadata_does_not_guess_unknown_currency_or_untyped_values() -> None:
    source = [
        {"extra_data": {"type": "payment_amount", "currency": "JPY", "new_value": 7500}},
        {"extra_data": {"type": "payment_amount", "currency": "UNKNOWN", "new_value": 7500}},
        {"extra_data": '{"old_value":5000,"new_value":7500}'},
        {"extra_data": "not JSON"},
    ]

    result = activity._normalize_activity_items(source)

    assert result[0]["extra_data_units"][0]["major_unit_divisor"] == 1
    assert result[1]["extra_data_units"] == [{
        "path": "/extra_data", "currency": "UNKNOWN", "unit": "minor_currency_units",
    }]
    assert "extra_data_units" not in result[2]
    assert "extra_data_units" not in result[3]
    assert source[0]["extra_data"]["new_value"] == 7500
