"""dry_run on the ten tools in meta_ads_mcp/tools/execution.py.

Design tests 2 (nothing leaves), 3 (the rehearsal is truthful), 4 (off means off) and
8 (secrets), what each rehearsal attaches as previous, and the description sentence.
None of the ten sends more than one change request, so none states later_requests.
"""

from __future__ import annotations

from dry_run_support import (  # first: blocks HTTP while the server is imported
    CannedGraph,
    assert_no_secrets,
    assert_rehearsal_is_truthful,
    network_blocked,
    no_http,  # noqa: F401 - fixture
    run_tool,
)

with network_blocked():
    import pytest

    from meta_ads_mcp.config import reload_settings
    from meta_ads_mcp.coordinator import mcp_server
    from meta_ads_mcp.tools import execution

pytestmark = pytest.mark.usefixtures("no_http")

REGISTERED = {tool.name: tool for tool in mcp_server.local_provider._components.values() if hasattr(tool, "fn")}

# Everything Meta could hold for object 123; a read returns only the fields it asks for.
STORED = {
    "id": "123",
    "account_id": "1",
    "name": "Spring",
    "status": "PAUSED",
    "effective_status": "ACTIVE",
    "adset_id": "456",
    "campaign_id": "789",
    "daily_budget": "5000",
    "bid_amount": "1250",
    "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
    "bid_constraints": {"roas_average_floor": 20000},
}


def _read(stored: dict, currency: str = "USD"):
    def answer(call):
        fields = (call.params or {}).get("fields", "").split(",")
        return {key: value for key, value in stored.items() if key in fields or key == "id"}

    return {
        "GET 123": answer,
        "GET act_1": {"id": "act_1", "currency": currency},
        "POST 123": {"success": True},
        "DELETE 123": {"success": True},
    }


ANSWERS = _read(STORED)

STATUS_TOOLS = [
    (execution.set_campaign_status, "campaign_id"),
    (execution.set_adset_status, "adset_id"),
    (execution.set_ad_status, "ad_id"),
]

# Every argument combination the rehearsal is checked on: (tool, arguments, answers).
CASES = [
    *[
        (tool, {id_name: "123", "status": status}, ANSWERS)
        for tool, id_name in STATUS_TOOLS
        for status in ("ACTIVE", "PAUSED", "ARCHIVED")
    ],
    (execution.delete_ad, {"ad_id": "123"}, ANSWERS),
    (execution.delete_adset, {"adset_id": "123"}, ANSWERS),
    (execution.update_campaign_budget, {"campaign_id": "123", "daily_budget": 20}, ANSWERS),
    (execution.update_campaign_budget, {"campaign_id": "123", "lifetime_budget": 99.99}, ANSWERS),
    (execution.update_campaign_budget, {"campaign_id": "123", "daily_budget": 7500}, _read(STORED, "JPY")),
    (execution.update_adset_budget, {"adset_id": "123", "daily_budget": 12.5}, ANSWERS),
    (execution.update_adset_budget, {"adset_id": "123", "lifetime_budget": 300}, ANSWERS),
    (execution.update_adset_bid_amount, {"adset_id": "123", "bid_amount": 19.99}, ANSWERS),
    (execution.update_adset_bid_strategy, {"adset_id": "123", "bid_strategy": "COST_CAP"}, ANSWERS),
    (
        execution.update_adset_bid_strategy,
        {"adset_id": "123", "bid_strategy": " COST_CAP ", "bid_amount": 2.5},
        ANSWERS,
    ),
    (
        execution.update_adset_bid_strategy,
        {"adset_id": "123", "bid_strategy": "LOWEST_COST_WITH_MIN_ROAS", "bid_constraints": {"roas_average_floor": 30000}},
        ANSWERS,
    ),
    (
        execution.update_adset_bid_strategy,
        {"adset_id": "123", "bid_strategy": "LOWEST_COST_WITHOUT_CAP", "bid_constraints": {}},
        ANSWERS,
    ),
    (
        # No stored bid amount and none given: the tool skips the currency read.
        execution.update_adset_bid_strategy,
        {"adset_id": "123", "bid_strategy": "LOWEST_COST_WITHOUT_CAP"},
        _read({key: value for key, value in STORED.items() if key != "bid_amount"}),
    ),
    (execution.update_campaign_bid_strategy, {"campaign_id": "123", "bid_strategy": "COST_CAP"}, ANSWERS),
]
CASE_IDS = [f"{tool.__name__}-{index}" for index, (tool, _arguments, _answers) in enumerate(CASES)]


@pytest.fixture(autouse=True)
def writable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("META_READ_ONLY", raising=False)
    reload_settings()


# Tests 2 and 3: nothing leaves, and would_send is the request the real call sends.


@pytest.mark.parametrize(("tool", "arguments", "answers"), CASES, ids=CASE_IDS)
def test_rehearsal_sends_nothing_and_is_truthful(monkeypatch, tool, arguments, answers) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers)
    assert len(check.real.change_calls()) == 1, "each of these tools sends exactly one change request"
    assert "later_requests" not in check.rehearsal
    assert "requests" not in check.rehearsal
    # The rehearsal makes the reads the real call makes before its change (the delete
    # tools add one read of their own, checked below).
    real_reads = [(call.endpoint, call.params) for call in check.real.calls if not call.is_change]
    rehearsal_reads = [(call.endpoint, call.params) for call in check.rehearsed.calls if not call.is_change]
    if tool in (execution.delete_ad, execution.delete_adset):
        assert real_reads == [] and len(rehearsal_reads) == 1
    else:
        assert rehearsal_reads == real_reads


# What each rehearsal attaches as previous.


@pytest.mark.parametrize(("tool", "id_name"), STATUS_TOOLS)
def test_status_rehearsal_attaches_the_status_read(monkeypatch, tool, id_name) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, {id_name: "123", "status": "ACTIVE"}, ANSWERS)
    assert check.rehearsal["previous"] == {"id": "123", "status": "PAUSED", "effective_status": "ACTIVE"}
    assert check.rehearsal["would_send"] == {"method": "POST", "path": "123", "data": {"status": "ACTIVE"}}


@pytest.mark.parametrize(
    ("tool", "id_name", "fields", "previous"),
    [
        (
            execution.delete_ad,
            "ad_id",
            "id,name,status,effective_status,adset_id",
            {"id": "123", "name": "Spring", "status": "PAUSED", "effective_status": "ACTIVE", "adset_id": "456"},
        ),
        (
            execution.delete_adset,
            "adset_id",
            "id,name,status,effective_status,campaign_id",
            {"id": "123", "name": "Spring", "status": "PAUSED", "effective_status": "ACTIVE", "campaign_id": "789"},
        ),
    ],
)
def test_delete_rehearsal_reads_the_object_and_the_real_delete_reads_nothing(
    monkeypatch, tool, id_name, fields, previous
) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, {id_name: "123"}, ANSWERS)
    assert check.rehearsal == {
        "ok": True,
        "action": tool.__name__,
        "dry_run": True,
        "sent": False,
        "would_send": {"method": "DELETE", "path": "123", "data": {}},
        "previous": previous,
        "message": f"Nothing was changed at Meta. would_send is the first change request {tool.__name__} would send for these arguments.",
    }
    assert [(call.method, call.endpoint, call.params) for call in check.rehearsed.calls] == [
        ("GET", "123", {"fields": fields}),
        ("DELETE", "123", None),
    ]
    assert [(call.method, call.endpoint) for call in check.real.calls] == [("DELETE", "123")]


@pytest.mark.parametrize(
    ("tool", "arguments", "answers"),
    [case for case in CASES if case[0].__name__.startswith("update_")],
    ids=[case_id for case_id, case in zip(CASE_IDS, CASES) if case[0].__name__.startswith("update_")],
)
def test_update_rehearsal_attaches_previous_in_the_form_the_real_response_uses(monkeypatch, tool, arguments, answers) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers)
    assert check.rehearsal["previous"] == check.real_result["previous"]
    amounts = {"daily_budget", "lifetime_budget", "bid_amount"}
    shows_an_amount = any(check.rehearsal["previous"].get(key) is not None for key in amounts)
    assert ("money_units" in check.rehearsal) == (shows_an_amount or bool(amounts & set(arguments)))


@pytest.mark.parametrize(
    ("currency", "amount", "sent", "previous", "units"),
    [
        (
            "USD", 12.5, 1250, 50.0,
            "amounts in previous are in USD; amounts in would_send are in the minor units Meta takes, "
            "so 12.50 is sent as 1250",
        ),
        ("JPY", 7500, 7500, 5000.0, "amounts in previous and would_send are both in whole JPY"),
    ],
)
def test_a_budget_rehearsal_says_which_unit_each_side_is_in(monkeypatch, currency, amount, sent, previous, units) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, execution.update_adset_budget, {"adset_id": "123", "daily_budget": amount}, _read(STORED, currency)
    )
    assert check.rehearsal["previous"] == {"daily_budget": previous, "lifetime_budget": None}
    assert check.rehearsal["would_send"]["data"] == {"daily_budget": sent}
    assert check.rehearsal["money_units"] == units


# Test 4: off means off. The requests and responses below are what these tools send and
# return on master (checked against master's execution.py when this test was written).

READ_STATUS = {"fields": "id,status,effective_status"}
READ_CURRENCY = ("GET", "act_1", {"fields": "currency"}, None)

OFF_CASES = [
    *[
        (
            tool,
            {id_name: "123", "status": "ACTIVE"},
            [("GET", "123", READ_STATUS, None), ("POST", "123", None, {"status": "ACTIVE"})],
            {
                "ok": True,
                "action": tool.__name__,
                "target": {id_name: "123"},
                "previous": {"status": "PAUSED"},
                "current": {"status": "ACTIVE"},
            },
        )
        for tool, id_name in STATUS_TOOLS
    ],
    *[
        (
            tool,
            {id_name: "123"},
            [("DELETE", "123", None, None)],
            {"ok": True, "action": tool.__name__, "target": {id_name: "123"}, "result": {"success": True}},
        )
        for tool, id_name in ((execution.delete_ad, "ad_id"), (execution.delete_adset, "adset_id"))
    ],
    *[
        (
            tool,
            {id_name: "123", "daily_budget": 20},
            [
                ("GET", "123", {"fields": "id,account_id,daily_budget,lifetime_budget"}, None),
                READ_CURRENCY,
                ("POST", "123", None, {"daily_budget": 2000}),
            ],
            {
                "ok": True,
                "action": tool.__name__,
                "target": {id_name: "123"},
                "previous": {"daily_budget": 50.0, "lifetime_budget": None},
                "current": {"daily_budget": 20},
            },
        )
        for tool, id_name in ((execution.update_campaign_budget, "campaign_id"), (execution.update_adset_budget, "adset_id"))
    ],
    (
        execution.update_adset_bid_amount,
        {"adset_id": "123", "bid_amount": 15},
        [
            ("GET", "123", {"fields": "id,account_id,bid_amount"}, None),
            READ_CURRENCY,
            ("POST", "123", None, {"bid_amount": 1500}),
        ],
        {
            "ok": True,
            "action": "update_adset_bid_amount",
            "target": {"adset_id": "123"},
            "previous": {"bid_amount": 12.5},
            "current": {"bid_amount": 15},
        },
    ),
    (
        execution.update_adset_bid_strategy,
        {"adset_id": "123", "bid_strategy": "COST_CAP", "bid_amount": 2.5},
        [
            ("GET", "123", {"fields": "id,account_id,bid_strategy,bid_amount,bid_constraints"}, None),
            READ_CURRENCY,
            ("POST", "123", None, {"bid_strategy": "COST_CAP", "bid_amount": 250}),
        ],
        {
            "ok": True,
            "action": "update_adset_bid_strategy",
            "target": {"adset_id": "123"},
            "previous": {
                "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
                "bid_amount": 12.5,
                "bid_constraints": {"roas_average_floor": 20000},
            },
            "current": {"bid_strategy": "COST_CAP", "bid_amount": 2.5},
        },
    ),
    (
        execution.update_campaign_bid_strategy,
        {"campaign_id": "123", "bid_strategy": "COST_CAP"},
        [("GET", "123", {"fields": "id,bid_strategy"}, None), ("POST", "123", None, {"bid_strategy": "COST_CAP"})],
        {
            "ok": True,
            "action": "update_campaign_bid_strategy",
            "target": {"campaign_id": "123"},
            "previous": {"bid_strategy": "LOWEST_COST_WITHOUT_CAP"},
            "current": {"bid_strategy": "COST_CAP"},
        },
    ),
]


@pytest.mark.parametrize("dry_run", ["absent", False])
@pytest.mark.parametrize(
    ("tool", "arguments", "requests", "response"), OFF_CASES, ids=[case[0].__name__ for case in OFF_CASES]
)
def test_off_means_off(monkeypatch, tool, arguments, requests, response, dry_run) -> None:
    graph = CannedGraph(monkeypatch, ANSWERS)
    called = arguments if dry_run == "absent" else {**arguments, "dry_run": dry_run}
    assert run_tool(tool, called) == response
    assert [(call.method, call.endpoint, call.params, call.data) for call in graph.calls] == requests
    assert [(call.method, call.endpoint) for call in graph.http] == [(method, path) for method, path, *_ in requests]


# Test 8: no secret in a rehearsal, with an app secret configured so that every read
# carries appsecret_proof.


@pytest.mark.parametrize(("tool", "arguments", "answers"), CASES, ids=CASE_IDS)
def test_no_token_or_appsecret_proof_in_any_rehearsal(monkeypatch, tool, arguments, answers) -> None:
    monkeypatch.setenv("META_APP_SECRET", "test-app-secret")
    reload_settings()
    graph = CannedGraph(monkeypatch, answers)
    rehearsal = run_tool(tool, {**arguments, "dry_run": True})
    proofs = [call.params["appsecret_proof"] for call in graph.http]
    assert proofs, "the rehearsal's reads carry the proof, so the setting is live"
    assert_no_secrets(rehearsal, "test-app-secret", *proofs)


# Documents: the sentence each description gains.


@pytest.mark.parametrize(
    ("name", "sentence"),
    [
        ("delete_ad", "dry_run reads the object and deletes nothing."),
        ("delete_adset", "dry_run reads the object and deletes nothing."),
        *[
            (name, "dry_run returns what would be sent and sends nothing.")
            for name in (
                "set_ad_status",
                "set_adset_status",
                "set_campaign_status",
                "update_adset_bid_amount",
                "update_adset_bid_strategy",
                "update_adset_budget",
                "update_campaign_bid_strategy",
                "update_campaign_budget",
            )
        ],
    ],
)
def test_description_states_what_dry_run_does(name, sentence) -> None:
    assert REGISTERED[name].description.endswith(" " + sentence)
