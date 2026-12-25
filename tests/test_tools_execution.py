"""Execution tool tests."""

from __future__ import annotations

import asyncio

import pytest

from meta_ads_mcp import money
from meta_ads_mcp.errors import MetaApiError
from meta_ads_mcp.tools import execution


class FakeExecutionClient:
    """Fake execution client."""

    def __init__(self, *, currency: str = "USD") -> None:
        self.currency = currency
        self.updated_payloads: list[tuple[str, dict[str, object]]] = []

    async def get_object(self, object_id: str, *, fields=None, params=None):
        if object_id == "act_123":
            assert fields == ["currency"]
            return {"id": object_id, "currency": self.currency}
        return {
            "id": object_id,
            "account_id": "123",
            "status": "PAUSED",
            "effective_status": "ACTIVE",
            "bid_amount": "1250" if self.currency != "JPY" else "1250",
            "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            "daily_budget": "5000" if self.currency != "JPY" else "5000",
            "lifetime_budget": "15000" if self.currency != "JPY" else "15000",
        }

    async def update_object(self, object_id: str, *, data):
        self.updated_payloads.append((object_id, data))
        return {"success": True}

    async def delete_object(self, object_id: str):
        return {"success": True, "id": object_id}


def test_set_campaign_status_returns_previous_and_current(monkeypatch) -> None:
    client = FakeExecutionClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    result = asyncio.run(execution.set_campaign_status(campaign_id="cmp_123", status="ACTIVE"))
    assert result["previous"]["status"] == "PAUSED"
    assert result["current"]["status"] == "ACTIVE"
    assert client.updated_payloads[0] == ("cmp_123", {"status": "ACTIVE"})


def test_set_adset_status_uses_effective_status_when_status_missing(monkeypatch) -> None:
    class EffectiveStatusClient(FakeExecutionClient):
        async def get_object(self, object_id: str, *, fields=None, params=None):
            payload = await super().get_object(object_id, fields=fields, params=params)
            payload["status"] = None
            return payload

    monkeypatch.setattr(execution, "get_graph_api_client", lambda: EffectiveStatusClient())
    result = asyncio.run(execution.set_adset_status(adset_id="adset_123", status="PAUSED"))
    assert result["previous"]["status"] == "ACTIVE"


def test_set_ad_status_rejects_invalid_status(monkeypatch) -> None:
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: FakeExecutionClient())
    with pytest.raises(execution.ValidationError):
        asyncio.run(execution.set_ad_status(ad_id="ad_123", status="DELETED"))


def test_delete_ad_and_adset_use_explicit_destructive_tools(monkeypatch) -> None:
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: FakeExecutionClient())
    ad = asyncio.run(execution.delete_ad(ad_id="ad_123"))
    adset = asyncio.run(execution.delete_adset(adset_id="adset_123"))
    assert ad["action"] == "delete_ad"
    assert ad["result"]["success"] is True
    assert adset["action"] == "delete_adset"


def test_update_campaign_budget_normalizes_previous_zero_decimal_currency(monkeypatch) -> None:
    client = FakeExecutionClient(currency="JPY")
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    result = asyncio.run(execution.update_campaign_budget(campaign_id="cmp_123", daily_budget=7500.0))
    assert result["previous"]["daily_budget"] == 5000.0
    assert result["current"]["daily_budget"] == 7500.0
    assert client.updated_payloads[0][1]["daily_budget"] == 7500


def test_update_adset_budget_requires_exactly_one_budget(monkeypatch) -> None:
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: FakeExecutionClient())
    with pytest.raises(execution.ValidationError):
        asyncio.run(execution.update_adset_budget(adset_id="adset_123"))
    with pytest.raises(execution.ValidationError):
        asyncio.run(
            execution.update_adset_budget(adset_id="adset_123", daily_budget=10.0, lifetime_budget=20.0)
        )


def test_a_budget_change_asks_for_the_currency_even_when_one_is_remembered(monkeypatch) -> None:
    """Reads may reuse a remembered currency; here a wrong one would send 50 instead of 5000."""
    client = FakeExecutionClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    monkeypatch.setitem(money._ACCOUNT_CURRENCIES, "act_123", "JPY")
    asyncio.run(execution.update_adset_budget(adset_id="adset_123", daily_budget=50.0))
    assert client.updated_payloads == [("adset_123", {"daily_budget": 5000})]


@pytest.mark.parametrize("daily_budget", [0, -1, float("nan")])
def test_update_adset_budget_rejects_invalid_value_before_client_lookup(
    monkeypatch,
    daily_budget,
) -> None:
    monkeypatch.setattr(
        execution,
        "get_graph_api_client",
        lambda: (_ for _ in ()).throw(AssertionError("client should not be created")),
    )
    with pytest.raises(execution.ValidationError, match="daily_budget"):
        asyncio.run(
            execution.update_adset_budget(
                adset_id="adset_123",
                daily_budget=daily_budget,
            )
        )


def test_update_adset_bid_amount_returns_previous_and_current(monkeypatch) -> None:
    client = FakeExecutionClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    result = asyncio.run(execution.update_adset_bid_amount(adset_id="adset_123", bid_amount=15.0))
    assert result["previous"]["bid_amount"] == 12.5
    assert result["current"]["bid_amount"] == 15.0
    assert client.updated_payloads[0] == ("adset_123", {"bid_amount": 1500})


def test_update_campaign_bid_strategy_updates_only_supported_campaign_field(monkeypatch) -> None:
    client = FakeExecutionClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    result = asyncio.run(
        execution.update_campaign_bid_strategy(
            campaign_id="cmp_123",
            bid_strategy="COST_CAP",
        )
    )
    assert result["previous"]["bid_strategy"] == "LOWEST_COST_WITHOUT_CAP"
    assert result["current"] == {"bid_strategy": "COST_CAP"}
    assert client.updated_payloads[0] == ("cmp_123", {"bid_strategy": "COST_CAP"})


def test_update_adset_bid_amount_encodes_exact_decimal(monkeypatch) -> None:
    client = FakeExecutionClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    asyncio.run(
        execution.update_adset_bid_amount(adset_id="adset_123", bid_amount=19.99)
    )
    assert client.updated_payloads[0] == ("adset_123", {"bid_amount": 1999})


def test_update_adset_bid_strategy_rejects_invalid_inputs(monkeypatch) -> None:
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: FakeExecutionClient())
    with pytest.raises(execution.ValidationError):
        asyncio.run(execution.update_adset_bid_strategy(adset_id="adset_123", bid_strategy=""))
    with pytest.raises(execution.ValidationError):
        asyncio.run(execution.update_adset_bid_strategy(adset_id="adset_123", bid_strategy="COST_CAP", bid_amount=0))


def test_update_adset_bid_strategy_supports_bid_constraints(monkeypatch) -> None:
    client = FakeExecutionClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    result = asyncio.run(
        execution.update_adset_bid_strategy(
            adset_id="adset_123",
            bid_strategy="LOWEST_COST_WITH_MIN_ROAS",
            bid_constraints={"roas_average_floor": 30000},
        )
    )
    assert client.updated_payloads[0][1] == {
        "bid_strategy": "LOWEST_COST_WITH_MIN_ROAS",
        "bid_constraints": {"roas_average_floor": 30000},
    }
    assert result["current"]["bid_constraints"] == {"roas_average_floor": 30000}


def test_update_adset_bid_strategy_sends_empty_bid_constraints_to_remove_the_floor(monkeypatch) -> None:
    """Meta's bid strategy guide removes roas_average_floor with bid_constraints={}; it is sent, not dropped."""
    client = FakeExecutionClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    result = asyncio.run(
        execution.update_adset_bid_strategy(
            adset_id="adset_123", bid_strategy="LOWEST_COST_WITHOUT_CAP", bid_constraints={},
        )
    )
    assert client.updated_payloads[0][1] == {"bid_strategy": "LOWEST_COST_WITHOUT_CAP", "bid_constraints": {}}
    assert result["current"]["bid_constraints"] == {}


@pytest.mark.parametrize(
    ("tool", "kwargs", "malformed_field"),
    [
        (
            execution.update_adset_budget,
            {"adset_id": "adset_123", "daily_budget": 20.0},
            "daily_budget",
        ),
        (
            execution.update_adset_bid_amount,
            {"adset_id": "adset_123", "bid_amount": 20.0},
            "bid_amount",
        ),
        (
            execution.update_adset_bid_strategy,
            {"adset_id": "adset_123", "bid_strategy": "COST_CAP"},
            "bid_amount",
        ),
    ],
)
def test_execution_decodes_previous_money_before_mutating(
    monkeypatch,
    tool,
    kwargs,
    malformed_field,
) -> None:
    class MalformedPreviousClient(FakeExecutionClient):
        async def get_object(self, object_id: str, *, fields=None, params=None):
            payload = await super().get_object(object_id, fields=fields, params=params)
            if object_id != "act_123":
                payload[malformed_field] = "not-a-number"
            return payload

    client = MalformedPreviousClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    with pytest.raises(execution.ValidationError, match=malformed_field):
        asyncio.run(tool(**kwargs))
    assert client.updated_payloads == []


class RecordingStatusClient(FakeExecutionClient):
    """Fake execution client that records every call in order."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.calls: list[tuple] = []

    async def get_object(self, object_id, *, fields=None, params=None):
        self.calls.append(("get", object_id, list(fields or []), params))
        return await super().get_object(object_id, fields=fields, params=params)

    async def update_object(self, object_id, *, data):
        self.calls.append(("update", object_id, dict(data)))
        return await super().update_object(object_id, data=data)


STATUS_TOOLS = [
    (execution.set_campaign_status, "campaign_id", "campaign"),
    (execution.set_adset_status, "adset_id", "adset"),
    (execution.set_ad_status, "ad_id", "ad"),
]


@pytest.mark.parametrize(("tool", "id_name", "object_type"), STATUS_TOOLS)
@pytest.mark.parametrize("status", ["ACTIVE", "PAUSED"])
def test_set_status_active_and_paused_calls_are_unchanged(monkeypatch, tool, id_name, object_type, status) -> None:
    """ACTIVE and PAUSED read the same fields, send the same request and return the same response as before."""
    client = RecordingStatusClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    result = asyncio.run(tool(**{id_name: "obj_1", "status": status}))
    assert client.calls == [
        ("get", "obj_1", ["id", "status", "effective_status"], None),
        ("update", "obj_1", {"status": status}),
    ]
    assert result == {
        "ok": True,
        "action": f"set_{object_type}_status",
        "target": {id_name: "obj_1"},
        "previous": {"status": "PAUSED"},
        "current": {"status": status},
    }


@pytest.mark.parametrize(("tool", "id_name", "object_type"), STATUS_TOOLS)
def test_set_status_accepts_archived(monkeypatch, tool, id_name, object_type) -> None:
    client = RecordingStatusClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    result = asyncio.run(tool(**{id_name: "obj_1", "status": "ARCHIVED"}))
    assert client.calls == [
        ("get", "obj_1", ["id", "status", "effective_status"], None),
        ("update", "obj_1", {"status": "ARCHIVED"}),
    ]
    assert result["previous"] == {"status": "PAUSED"}
    assert result["current"] == {"status": "ARCHIVED"}


@pytest.mark.parametrize(("tool", "id_name", "object_type"), STATUS_TOOLS)
@pytest.mark.parametrize("status", ["DELETED", "archived", "", "INHERITED_FROM_SOURCE"])
def test_set_status_rejects_other_values(monkeypatch, tool, id_name, object_type, status) -> None:
    client = RecordingStatusClient()
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    with pytest.raises(execution.ValidationError, match="ACTIVE, PAUSED or ARCHIVED"):
        asyncio.run(tool(**{id_name: "obj_1", "status": status}))
    assert not [call for call in client.calls if call[0] == "update"]


@pytest.mark.parametrize(("tool", "id_name", "object_type"), STATUS_TOOLS)
def test_set_status_docstring_says_archiving_cannot_be_undone_here(tool, id_name, object_type) -> None:
    doc = tool.__doc__ or ""
    assert "ARCHIVED" in doc
    assert "cannot be restored to active from this server" in doc
    assert "+" not in doc


# Round thirty-three (review R33, EE3): the object read supplies the account whose currency
# prices the amount written. An answer naming a different object must not decide that amount.
class _NamedReadClient(FakeExecutionClient):
    def __init__(self, named) -> None:
        super().__init__()
        self.named = named

    async def get_object(self, object_id: str, *, fields=None, params=None):
        payload = await super().get_object(object_id, fields=fields, params=params)
        if object_id.startswith("act_") or self.named == "same":
            return payload
        if self.named is None:
            payload.pop("id")
        else:
            payload["id"] = self.named
        return payload


_MONEY_WRITES = [
    (execution.update_campaign_budget, {"campaign_id": "970000", "daily_budget": 60}, {"daily_budget": 6000}),
    (execution.update_adset_budget, {"adset_id": "970000", "lifetime_budget": 160}, {"lifetime_budget": 16000}),
    (execution.update_adset_bid_amount, {"adset_id": "970000", "bid_amount": 2.5}, {"bid_amount": 250}),
    (
        execution.update_adset_bid_strategy,
        {"adset_id": "970000", "bid_strategy": "COST_CAP", "bid_amount": 2.5},
        {"bid_strategy": "COST_CAP", "bid_amount": 250},
    ),
]
_MONEY_IDS = ["campaign-budget", "adset-budget", "bid-amount", "bid-strategy-with-amount"]


@pytest.mark.parametrize(("tool", "kwargs", "sent"), _MONEY_WRITES, ids=_MONEY_IDS)
def test_ee3_money_write_stops_when_the_read_names_another_object(monkeypatch, tool, kwargs, sent) -> None:
    client = _NamedReadClient("970999")
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    with pytest.raises(MetaApiError, match="different object.*nothing was changed"):
        asyncio.run(tool(**kwargs))
    assert client.updated_payloads == []


@pytest.mark.parametrize("named", ["same", 970000, None], ids=["same-text", "same-number", "no-id"])
@pytest.mark.parametrize(("tool", "kwargs", "sent"), _MONEY_WRITES, ids=_MONEY_IDS)
def test_money_write_reads_an_ordinary_answer_as_before(monkeypatch, tool, kwargs, sent, named) -> None:
    client = _NamedReadClient(named)
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    asyncio.run(tool(**kwargs))
    assert client.updated_payloads == [("970000", sent)]


@pytest.mark.parametrize(("tool", "kwargs"), [
    (execution.set_campaign_status, {"campaign_id": "970000", "status": "PAUSED"}),
    (execution.update_campaign_bid_strategy, {"campaign_id": "970000", "bid_strategy": "COST_CAP"}),
    (execution.update_adset_bid_strategy, {"adset_id": "970000", "bid_strategy": "COST_CAP"}),
], ids=["status", "campaign-bid-strategy", "adset-bid-strategy-without-amount"])
def test_display_only_read_naming_another_object_is_left_as_before(monkeypatch, tool, kwargs) -> None:
    """Accepted class: the write does not depend on the read, which only supplies previous."""
    client = _NamedReadClient("970999")
    monkeypatch.setattr(execution, "get_graph_api_client", lambda: client)
    asyncio.run(tool(**kwargs))
    assert len(client.updated_payloads) == 1
