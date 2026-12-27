"""dry_run on six tools in meta_ads_mcp/tools/audiences.py and three in meta_ads_mcp/tools/experiments.py.

Design tests 2 (nothing leaves), 3 (the rehearsal is truthful), 4 (off means off), 6 (errors)
and 8 (secrets) for each tool and each argument combination that changes which requests are
sent; what each rehearsal attaches (previous, the upload summary) and states (later_requests);
the input schema; and, for the two customer-list upload tools, that their registration and
argument-privacy handling still work with dry_run.
"""

from __future__ import annotations

from dry_run_support import (  # first: blocks HTTP while the server is imported
    CannedGraph,
    Reply,
    assert_no_secrets,
    assert_rehearsal_is_truthful,
    network_blocked,
    no_http,  # noqa: F401 - fixture
    run_tool,
)

with network_blocked():
    import asyncio
    import hashlib
    import json
    import logging
    from datetime import datetime, timezone
    from types import SimpleNamespace

    import pytest
    from fastmcp.exceptions import ToolError
    from fastmcp.tools import Tool

    from meta_ads_mcp.config import reload_settings
    from meta_ads_mcp.coordinator import mcp_server
    from meta_ads_mcp.errors import MetaApiError, NotFoundError, ValidationError
    from meta_ads_mcp.tools import audiences, experiments

pytestmark = pytest.mark.usefixtures("no_http")

REGISTERED = {tool.name: tool for tool in mcp_server.local_provider._components.values() if hasattr(tool, "fn")}

NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
NOW_TS = int(NOW.timestamp())
FUTURE_START = "2026-12-01T00:00:00+00:00"
FUTURE_END = "2026-12-15T00:00:00+00:00"
FUTURE_START_TS = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
FUTURE_END_TS = int(datetime(2026, 12, 15, tzinfo=timezone.utc).timestamp())
SESSION_ID = 42  # secrets.randbelow is fixed to 41 below; the tool adds 1


@pytest.fixture(autouse=True)
def writable_and_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Writes allowed, a fixed clock for the study tools, and a fixed upload session id."""
    monkeypatch.delenv("META_READ_ONLY", raising=False)
    reload_settings()
    monkeypatch.setattr(experiments, "_now", lambda: NOW)
    monkeypatch.setattr(audiences, "secrets", SimpleNamespace(randbelow=lambda bound: SESSION_ID - 1))


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _fields_of(stored: dict):
    """A canned read that returns only the fields asked for (and id)."""

    def answer(call):
        fields = (call.params or {}).get("fields", "").split(",")
        return {key: value for key, value in stored.items() if key in fields or key == "id"}

    return answer


# --- Stored objects and canned answers -------------------------------------------------

AUDIENCE = {
    "id": "123",
    "name": "Old name",
    "subtype": "WEBSITE",
    "approximate_count_lower_bound": 1000,
    "approximate_count_upper_bound": 1200,
    "time_updated": 1700000000,
    "operation_status": {"code": 200, "description": "Normal"},
    "description": "Old description",
    "customer_file_source": "USER_PROVIDED_ONLY",
    "retention_days": 30,
    "rule": {"inclusions": {"operator": "or", "rules": [{"event_sources": [{"id": "1", "type": "pixel"}]}]}},
    "audience_labels": ["GENERAL_CUSTOMERS"],
}
AUDIENCE_ANSWERS = {
    "GET 123": _fields_of(AUDIENCE),
    "POST 123": {"success": True},
    "DELETE 123": {"success": True},
    "POST act_123/customaudiences": {"id": "555"},
}
AUDIENCE_READ = (
    "id,name,subtype,approximate_count_lower_bound,approximate_count_upper_bound,time_updated,"
    "operation_status,description,customer_file_source,retention_days,lookalike_spec"
)
NEW_RULE = {"inclusions": {"operator": "or", "rules": [{"event_sources": [{"id": "2", "type": "pixel"}]}]}}

UPLOAD_ANSWER = {"audience_id": "123", "session_id": str(SESSION_ID), "num_received": 1, "num_invalid_entries": 0}
UPLOAD_ANSWERS = {"POST 123/users": UPLOAD_ANSWER, "DELETE 123/users": UPLOAD_ANSWER}
RAW_EMAILS = [f"Person.{index}@Example.com" for index in range(5)]
HASHES = [_sha(email.lower()) for email in RAW_EMAILS]

RUNNING_STUDY = {
    "id": "123", "name": "Old name", "description": "Old", "type": "SPLIT_TEST",
    "start_time": "2026-11-01T00:00:00+0000", "end_time": "2026-11-30T00:00:00+0000",
    "cooldown_start_time": "2026-11-01T00:00:00+0000",
}
SCHEDULED_STUDY = {**RUNNING_STUDY, "start_time": "2026-12-01T00:00:00+0000", "end_time": "2026-12-20T00:00:00+0000"}


def _study_answers(stored: dict) -> dict:
    return {
        "GET 123": _fields_of(stored),
        "POST 123": {"success": True},
        "DELETE 123": {"success": True},
        "GET act_123": {"id": "act_123", "business": {"id": "456"}},
        "POST 456/ad_studies": {"id": "777"},
        "POST 999/ad_studies": {"id": "777"},
    }


STUDY_READ = "id,name,description,type,start_time,end_time,observation_end_time,canceled_time"
LIFT_CELLS = [{"name": "Test", "treatment_percentage": 90, "control_percentage": 10}]
LIFT_OBJECTIVES = [{"name": "Purchases", "adspixels": [{"id": "88", "event_names": ["fb_pixel_purchase"]}]}]
LIFT = {
    "account_id": "123", "name": "Lift", "cells": LIFT_CELLS, "objectives": LIFT_OBJECTIVES,
    "start_time": FUTURE_START, "end_time": FUTURE_END,
}


def _rows(count: int) -> list[list[str]]:
    return [[email] for email in RAW_EMAILS[:count]]


# Every argument combination each rehearsal is checked on: (tool, arguments, answers).
CASES = [
    # create_custom_audience: one POST, no read, whatever the arguments.
    (audiences.create_custom_audience, {"account_id": "123", "name": "List"}, AUDIENCE_ANSWERS),
    (
        audiences.create_custom_audience,
        {
            "account_id": "act_123", "name": "Buyers", "subtype": "CUSTOM", "description": "From the shop",
            "customer_file_source": "USER_PROVIDED_ONLY", "prefill": True, "is_value_based": True,
            "audience_labels": ["HIGH_VALUE_CUSTOMERS", "recent_purchasers"],
        },
        AUDIENCE_ANSWERS,
    ),
    (
        audiences.create_custom_audience,
        {"account_id": "123", "name": "Site", "subtype": "WEBSITE", "retention_days": 30, "rule": NEW_RULE,
         "params": {"opt_out_link": "https://example.com/opt-out"}},
        AUDIENCE_ANSWERS,
    ),
    # create_lookalike_audience: one POST, no read.
    (audiences.create_lookalike_audience, {"account_id": "123", "name": "LAL", "origin_audience_id": "321", "country": "us"}, AUDIENCE_ANSWERS),
    (
        audiences.create_lookalike_audience,
        {"account_id": "123", "name": "LAL", "origin_audience_id": "321", "countries": ["US", "CA"],
         "ratio": 0.05, "starting_ratio": 0.01, "description": "Top 5%", "params": {"allowed_domains": ["example.com"]}},
        AUDIENCE_ANSWERS,
    ),
    # update_custom_audience: one GET (its fields depend on what changes), then one POST.
    (audiences.update_custom_audience, {"audience_id": "123", "name": "New name"}, AUDIENCE_ANSWERS),
    (audiences.update_custom_audience, {"audience_id": "123", "rule": NEW_RULE}, AUDIENCE_ANSWERS),
    (audiences.update_custom_audience, {"audience_id": "123", "rule": json.dumps(NEW_RULE), "retention_days": 60}, AUDIENCE_ANSWERS),
    (audiences.update_custom_audience, {"audience_id": "123", "audience_labels": ["AT_RISK"]}, AUDIENCE_ANSWERS),
    (audiences.update_custom_audience, {"audience_id": "123", "audience_labels": []}, AUDIENCE_ANSWERS),
    (audiences.update_custom_audience, {"audience_id": "123", "rule": NEW_RULE, "audience_labels": ["AT_RISK"], "description": ""}, AUDIENCE_ANSWERS),
    (audiences.update_custom_audience, {"audience_id": "123", "params": {"rule": NEW_RULE}}, AUDIENCE_ANSWERS),
    (audiences.update_custom_audience, {"audience_id": "123", "params": {"audience_labels": ["AT_RISK"]}}, AUDIENCE_ANSWERS),
    # delete_audience: the real call sends one DELETE; the rehearsal reads the audience first.
    (audiences.delete_audience, {"audience_id": "123"}, AUDIENCE_ANSWERS),
    # create_lift_study: reads the account's business unless business_id is given, then one POST.
    (experiments.create_lift_study, LIFT, _study_answers(RUNNING_STUDY)),
    (experiments.create_lift_study, {**LIFT, "business_id": "999"}, _study_answers(RUNNING_STUDY)),
    (
        experiments.create_lift_study,
        {
            **LIFT,
            "cells": [
                {"name": "A", "treatment_percentage": 45, "control_percentage": 5, "campaign_ids": ["11"]},
                {"name": "B", "treatment_percentage": 45, "control_percentage": 5, "ad_account_ids": ["act_12"]},
            ],
            "objectives": [
                {"name": "Purchases", "is_primary": True, "adspixels": [{"id": "88", "event_names": ["fb_pixel_purchase"]}]},
                {"name": "Leads", "type": "conversions", "customconversions": [{"id": "89"}]},
            ],
            "description": "Holdout", "observation_end_time": "2026-12-22T00:00:00Z", "params": {"viewers": ["13"]},
        },
        _study_answers(RUNNING_STUDY),
    ),
    # update_ad_study: one GET (more fields when params change readable fields), then one POST.
    (experiments.update_ad_study, {"study_id": "123", "name": " New name "}, _study_answers(RUNNING_STUDY)),
    (experiments.update_ad_study, {"study_id": "123", "description": ""}, _study_answers(RUNNING_STUDY)),
    (experiments.update_ad_study, {"study_id": "123", "end_time": "2026-11-20T00:00:00Z"}, _study_answers(RUNNING_STUDY)),
    (
        experiments.update_ad_study,
        {"study_id": "123", "start_time": "2026-12-02T00:00:00Z", "end_time": FUTURE_END},
        _study_answers(SCHEDULED_STUDY),
    ),
    (
        experiments.update_ad_study,
        {"study_id": "123", "params": {"cooldown_start_time": FUTURE_START_TS, "confidence_level": 90}},
        _study_answers(RUNNING_STUDY),
    ),
    (
        experiments.update_ad_study,
        {"study_id": "123", "params": {"creative_test_config": {"daily_budget": 15000}}},
        _study_answers(RUNNING_STUDY),
    ),
    # cancel_ad_study: one GET, then a DELETE (not started) or a POST of end_time (running).
    (experiments.cancel_ad_study, {"study_id": "123"}, _study_answers(SCHEDULED_STUDY)),
    (experiments.cancel_ad_study, {"study_id": "123"}, _study_answers(RUNNING_STUDY)),
]
CASE_IDS = [f"{tool.__name__}-{index}" for index, (tool, _arguments, _answers) in enumerate(CASES)]

# The upload tools, with the show= function their rehearsal uses.
UPLOAD_TOOLS = [audiences.add_audience_users, audiences.remove_audience_users]
UPLOAD_METHOD = {"add_audience_users": "POST", "remove_audience_users": "DELETE"}


def SHOW(request: dict) -> dict:  # noqa: N802 - the show= function, named as the check's argument
    return audiences._shown_upload_request(request)


UPLOAD_LATER = (
    "When upload.batches is more than 1, one more request follows for each remaining batch of up to "
    "10,000 rows, in the same upload session, the last with last_batch_flag true."
)


# --- Tests 2 and 3: nothing leaves, and would_send is the request the real call sends ----


@pytest.mark.parametrize(("tool", "arguments", "answers"), CASES, ids=CASE_IDS)
def test_rehearsal_sends_nothing_and_is_truthful(monkeypatch, tool, arguments, answers) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers)
    assert len(check.real.change_calls()) == 1, "each of these argument sets sends exactly one change request"
    assert "later_requests" not in check.rehearsal
    assert "requests" not in check.rehearsal
    real_reads = [(call.endpoint, call.params) for call in check.real.calls if not call.is_change]
    rehearsal_reads = [(call.endpoint, call.params) for call in check.rehearsed.calls if not call.is_change]
    if tool is audiences.delete_audience:
        assert real_reads == [] and rehearsal_reads == [("123", {"fields": "id,name,operation_status"})]
    else:
        assert rehearsal_reads == real_reads


UPLOAD_CASES = [
    ({"audience_id": "123", "schema": ["EMAIL"], "rows": _rows(2)}, 1),
    ({"audience_id": "123", "schema": "email", "rows": [[HASHES[0]], [HASHES[1].upper()]], "pre_hashed": True}, 1),
    ({"audience_id": "123", "schema": ["EMAIL", "COUNTRY"], "rows": [[RAW_EMAILS[0], "us"], ["", "  "], [RAW_EMAILS[1], ""]]}, 1),
]


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
@pytest.mark.parametrize(("arguments", "batches"), UPLOAD_CASES, ids=["rows", "pre-hashed", "dropped-and-invalid"])
def test_upload_rehearsal_sends_nothing_and_is_truthful(monkeypatch, tool, arguments, batches) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, UPLOAD_ANSWERS, show=SHOW)
    assert len(check.real.change_calls()) == batches
    assert check.rehearsal["later_requests"] == UPLOAD_LATER
    assert "requests" not in check.rehearsal
    sent_hashes = [value for call in check.real.change_calls() for row in call.data["payload"]["data"] for value in row if value]
    assert sent_hashes
    assert_no_secrets(check.rehearsal, *sent_hashes, *RAW_EMAILS, *[email.lower() for email in RAW_EMAILS])


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
def test_upload_rehearsal_from_a_file(monkeypatch, tmp_path, tool) -> None:
    csv_path = tmp_path / "customers.csv"  # tests/conftest.py makes tmp_path the upload folder
    csv_path.write_text("email,notes\n" + "".join(f"{email},vip-note-{index}\n" for index, email in enumerate(RAW_EMAILS[:3])))
    arguments = {"audience_id": "123", "schema": ["EMAIL"], "file_path": str(csv_path)}
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, UPLOAD_ANSWERS, show=SHOW)
    assert check.rehearsal["upload"] == {"rows_read": 3, "rows_to_send": 3, "rows_dropped": 0, "invalid_values": 0, "batches": 1}
    assert check.rehearsal["would_send"]["data"]["payload"]["rows_in_batch"] == 3
    assert_no_secrets(check.rehearsal, *HASHES, *RAW_EMAILS, "vip-note", str(csv_path))


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
def test_upload_rehearsal_of_several_batches_shows_the_first_and_summarizes_the_rest(monkeypatch, tool) -> None:
    monkeypatch.setattr(audiences, "AUDIENCE_USERS_BATCH_SIZE", 2)
    arguments = {"audience_id": "123", "schema": ["EMAIL"], "rows": _rows(5)}
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, UPLOAD_ANSWERS, show=SHOW)
    method = UPLOAD_METHOD[tool.__name__]
    # The real upload sends three batches in one session; the rehearsal stops at the first.
    assert [(call.method, call.endpoint) for call in check.real.calls] == [(method, "123/users")] * 3
    assert [(call.method, call.endpoint) for call in check.rehearsed.calls] == [(method, "123/users")]
    assert check.rehearsal == {
        "ok": True,
        "action": tool.__name__,
        "dry_run": True,
        "sent": False,
        "would_send": {
            "method": method,
            "path": "123/users",
            "data": {
                "payload": {
                    "schema": ["EMAIL"],
                    "rows_in_batch": 2,
                    "data": "not shown: the hashed customer values in this batch",
                },
                "session": {
                    "session_id": str(SESSION_ID),
                    "batch_seq": 1,
                    "last_batch_flag": False,
                    "estimated_num_total": 5,
                },
            },
        },
        "upload": {"rows_read": 5, "rows_to_send": 5, "rows_dropped": 0, "invalid_values": 0, "batches": 3},
        "later_requests": UPLOAD_LATER,
        "message": f"Nothing was changed at Meta. would_send is the first change request {tool.__name__} would send for these arguments.",
    }
    assert_no_secrets(check.rehearsal, *HASHES, *RAW_EMAILS)


def test_upload_summary_counts_dropped_rows_and_invalid_values(monkeypatch) -> None:
    arguments = {"audience_id": "123", "schema": ["EMAIL", "COUNTRY"], "rows": [[RAW_EMAILS[0], "us"], ["", "  "], [RAW_EMAILS[1], "zz"]]}
    check = assert_rehearsal_is_truthful(monkeypatch, audiences.add_audience_users, arguments, UPLOAD_ANSWERS, show=SHOW)
    real = check.real_result
    assert check.rehearsal["upload"] == {
        "rows_read": real["rows_read"],
        "rows_to_send": real["rows_sent"],
        "rows_dropped": real["rows_dropped"],
        "invalid_values": real["invalid_values"],
        "batches": real["session"]["batches"],
    } == {"rows_read": 3, "rows_to_send": 2, "rows_dropped": 1, "invalid_values": 3, "batches": 1}


# --- What each rehearsal attaches as previous --------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments", "answers"),
    [case for case in CASES if case[0] in (audiences.update_custom_audience, experiments.update_ad_study, experiments.cancel_ad_study)],
    ids=[case_id for case_id, case in zip(CASE_IDS, CASES) if case[0] in (audiences.update_custom_audience, experiments.update_ad_study, experiments.cancel_ad_study)],
)
def test_rehearsal_attaches_previous_in_the_form_the_real_response_uses(monkeypatch, tool, arguments, answers) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers)
    assert check.rehearsal["previous"] == check.real_result["previous"]


def test_update_custom_audience_previous_holds_the_rule_and_labels_read(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, audiences.update_custom_audience,
        {"audience_id": "123", "rule": NEW_RULE, "audience_labels": ["AT_RISK"]}, AUDIENCE_ANSWERS,
    )
    assert check.rehearsal["previous"] == {
        "name": "Old name",
        "description": "Old description",
        "retention_days": 30,
        "customer_file_source": "USER_PROVIDED_ONLY",
        "rule": AUDIENCE["rule"],
        "audience_labels": ["GENERAL_CUSTOMERS"],
    }
    assert check.rehearsal["would_send"] == {
        "method": "POST", "path": "123", "data": {"rule": NEW_RULE, "audience_labels": ["AT_RISK"]},
    }


def test_delete_audience_rehearsal_reads_the_audience_and_the_real_delete_reads_nothing(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, audiences.delete_audience, {"audience_id": "123"}, AUDIENCE_ANSWERS)
    assert check.rehearsal == {
        "ok": True,
        "action": "delete_audience",
        "dry_run": True,
        "sent": False,
        "would_send": {"method": "DELETE", "path": "123", "data": {}},
        "previous": {"id": "123", "name": "Old name", "operation_status": {"code": 200, "description": "Normal"}},
        "message": "Nothing was changed at Meta. would_send is the first change request delete_audience would send for these arguments.",
    }
    assert [(call.method, call.endpoint, call.params) for call in check.rehearsed.calls] == [
        ("GET", "123", {"fields": "id,name,operation_status"}),
        ("DELETE", "123", None),
    ]
    assert [(call.method, call.endpoint) for call in check.real.calls] == [("DELETE", "123")]


def test_delete_audience_preview_fields_are_ones_get_audience_requests() -> None:
    assert set(audiences._DELETE_PREVIEW_FIELDS) <= set(audiences.AUDIENCE_FIELDS)


def test_update_ad_study_previous_names_values_it_could_not_read(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, experiments.update_ad_study,
        {"study_id": "123", "params": {"cooldown_start_time": FUTURE_START_TS, "confidence_level": 90}},
        _study_answers(RUNNING_STUDY),
    )
    reads = [call.params for call in check.rehearsed.calls if not call.is_change]
    assert reads == [{"fields": STUDY_READ + ",cooldown_start_time"}]
    assert check.rehearsal["previous"] == {
        "name": "Old name", "description": "Old", "type": "SPLIT_TEST", "state": "running",
        "start_time": "2026-11-01T00:00:00+0000", "end_time": "2026-11-30T00:00:00+0000",
        "observation_end_time": None, "canceled_time": None,
        "cooldown_start_time": "2026-11-01T00:00:00+0000",
        "unavailable_previous_values": {
            "confidence_level": "Not readable: Meta's Ad Study reference lists no readable field with this name, "
            "so its value before this edit could not be read.",
        },
    }


@pytest.mark.parametrize(
    ("stored", "would_send", "state"),
    [
        (SCHEDULED_STUDY, {"method": "DELETE", "path": "123", "data": {}}, "scheduled"),
        (RUNNING_STUDY, {"method": "POST", "path": "123", "data": {"end_time": NOW_TS + 60}}, "running"),
    ],
    ids=["not-started-deletes", "running-ends-early"],
)
def test_cancel_ad_study_rehearsal_shows_which_request_and_the_prior_state(monkeypatch, stored, would_send, state) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, experiments.cancel_ad_study, {"study_id": "123"}, _study_answers(stored))
    assert check.rehearsal["would_send"] == would_send
    assert check.rehearsal["previous"] == {
        "name": "Old name", "description": "Old", "type": "SPLIT_TEST", "state": state,
        "start_time": stored["start_time"], "end_time": stored["end_time"],
        "observation_end_time": None, "canceled_time": None,
    }
    assert [(call.method, call.endpoint, call.params) for call in check.rehearsed.calls][0] == ("GET", "123", {"fields": STUDY_READ})


@pytest.mark.parametrize(
    "stored",
    [
        {**RUNNING_STUDY, "end_time": "2026-11-05T00:00:00+0000"},
        {**RUNNING_STUDY, "canceled_time": "2026-11-03T00:00:00+0000"},
        {**RUNNING_STUDY, "end_time": "2026-11-12T12:00:30+0000"},
        {**RUNNING_STUDY, "canceled_time": "not a time"},
    ],
    ids=["ended", "canceled", "ends-within-grace", "unknown"],
)
def test_cancel_ad_study_rehearsal_that_finds_nothing_to_send_returns_its_own_response_marked(monkeypatch, stored) -> None:
    real_graph = CannedGraph(monkeypatch, _study_answers(stored))
    real = run_tool(experiments.cancel_ad_study, {"study_id": "123"})
    assert real_graph.change_calls() == []
    graph = CannedGraph(monkeypatch, _study_answers(stored))
    rehearsal = run_tool(experiments.cancel_ad_study, {"study_id": "123", "dry_run": True})
    graph.assert_nothing_left()
    assert rehearsal == {**real, "dry_run": True, "sent": False, "would_send": None}
    assert rehearsal["ok"] is False and rehearsal["current"]["operation"] == "none"


@pytest.mark.parametrize(
    ("tool", "arguments", "answers"),
    [case for case in CASES if case[0] in (audiences.create_custom_audience, audiences.create_lookalike_audience, experiments.create_lift_study)],
    ids=[case_id for case_id, case in zip(CASE_IDS, CASES) if case[0] in (audiences.create_custom_audience, audiences.create_lookalike_audience, experiments.create_lift_study)],
)
def test_create_rehearsal_attaches_nothing(monkeypatch, tool, arguments, answers) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers)
    assert set(check.rehearsal) == {"ok", "action", "dry_run", "sent", "would_send", "message"}


def test_create_lift_study_rehearsal_shows_the_business_it_read(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, experiments.create_lift_study, LIFT, _study_answers(RUNNING_STUDY))
    assert [(call.method, call.endpoint, call.params) for call in check.rehearsed.calls] == [
        ("GET", "act_123", {"fields": "business"}),
        ("POST", "456/ad_studies", None),
    ]
    assert check.rehearsal["would_send"] == {
        "method": "POST",
        "path": "456/ad_studies",
        "data": {
            "name": "Lift", "type": "LIFT",
            "cells": [{"name": "Test", "treatment_percentage": 90, "control_percentage": 10, "adaccounts": ["123"]}],
            "objectives": [{"name": "Purchases", "type": "CONVERSIONS", "is_primary": True,
                            "adspixels": [{"id": "88", "event_names": ["fb_pixel_purchase"]}]}],
            "start_time": FUTURE_START_TS, "end_time": FUTURE_END_TS, "observation_end_time": FUTURE_END_TS,
        },
    }


# --- Test 4: off means off ----------------------------------------------------------------
# The requests and responses below are what these tools send and return before this change
# (checked against the tool files at commit 63bdc94 when this test was written).

UPLOAD_PRIVACY_NOTE = "No row values or hashes are returned; the sample invalid entries Meta sends back are discarded."


def _upload_response(action: str) -> dict:
    return {
        "ok": True,
        "action": action,
        "target": {"audience_id": "123"},
        "source": "rows",
        "schema": ["EMAIL"],
        "hashing": "sha256_by_server",
        "rows_read": 1,
        "rows_sent": 1,
        "rows_dropped": 0,
        "invalid_values": 0,
        "session": {"session_id": str(SESSION_ID), "batches": 1, "last_batch_flag_sent": True},
        "meta": {"num_received": 1, "num_received_as_of_batch": 1, "num_invalid_entries": 0},
        "batches": [{"batch_seq": 1, "rows_sent": 1, "num_received": 1, "num_invalid_entries": 0}],
        "privacy_note": UPLOAD_PRIVACY_NOTE,
    }


UPLOAD_DATA = {
    "payload": {"schema": ["EMAIL"], "data": [[HASHES[0]]]},
    "session": {"session_id": SESSION_ID, "batch_seq": 1, "last_batch_flag": True, "estimated_num_total": 1},
}
STUDY_PREVIOUS_RUNNING = {
    "name": "Old name", "description": "Old", "type": "SPLIT_TEST", "state": "running",
    "start_time": "2026-11-01T00:00:00+0000", "end_time": "2026-11-30T00:00:00+0000",
    "observation_end_time": None, "canceled_time": None,
}
LIFT_DATA = {
    "name": "Lift", "type": "LIFT",
    "cells": [{"name": "Test", "treatment_percentage": 90, "control_percentage": 10, "adaccounts": ["123"]}],
    "objectives": [{"name": "Purchases", "type": "CONVERSIONS", "is_primary": True,
                    "adspixels": [{"id": "88", "event_names": ["fb_pixel_purchase"]}]}],
    "start_time": FUTURE_START_TS, "end_time": FUTURE_END_TS, "observation_end_time": FUTURE_END_TS,
}

OFF_CASES = [
    (
        audiences.create_custom_audience,
        {"account_id": "123", "name": "List"},
        AUDIENCE_ANSWERS,
        [("POST", "act_123/customaudiences", None, {"name": "List", "subtype": "CUSTOM", "prefill": False})],
        {"ok": True, "action": "create_custom_audience", "target": {"account_id": "act_123"}, "created": {"id": "555"}},
    ),
    (
        audiences.create_lookalike_audience,
        {"account_id": "123", "name": "LAL", "origin_audience_id": "321", "country": "us", "ratio": 0.02},
        AUDIENCE_ANSWERS,
        [(
            "POST", "act_123/customaudiences", None,
            {"name": "LAL", "subtype": "LOOKALIKE", "origin_audience_id": "321",
             "lookalike_spec": {"type": "custom_ratio", "country": "US", "ratio": 0.02}},
        )],
        {"ok": True, "action": "create_lookalike_audience", "target": {"account_id": "act_123", "origin_audience_id": "321"},
         "created": {"id": "555"}},
    ),
    (
        audiences.update_custom_audience,
        {"audience_id": "123", "name": "New name", "audience_labels": ["at_risk"]},
        AUDIENCE_ANSWERS,
        [
            ("GET", "123", {"fields": AUDIENCE_READ + ",audience_labels"}, None),
            ("POST", "123", None, {"name": "New name", "audience_labels": ["AT_RISK"]}),
        ],
        {
            "ok": True, "action": "update_custom_audience", "target": {"audience_id": "123"},
            "previous": {"name": "Old name", "description": "Old description", "retention_days": 30,
                         "customer_file_source": "USER_PROVIDED_ONLY", "audience_labels": ["GENERAL_CUSTOMERS"]},
            "current": {"name": "New name", "audience_labels": ["AT_RISK"]},
        },
    ),
    (
        audiences.update_custom_audience,
        {"audience_id": "123", "rule": NEW_RULE},
        AUDIENCE_ANSWERS,
        [("GET", "123", {"fields": AUDIENCE_READ + ",rule"}, None), ("POST", "123", None, {"rule": NEW_RULE})],
        {
            "ok": True, "action": "update_custom_audience", "target": {"audience_id": "123"},
            "previous": {"name": "Old name", "description": "Old description", "retention_days": 30,
                         "customer_file_source": "USER_PROVIDED_ONLY", "rule": AUDIENCE["rule"]},
            "current": {"rule": NEW_RULE},
        },
    ),
    (
        audiences.delete_audience,
        {"audience_id": "123"},
        AUDIENCE_ANSWERS,
        [("DELETE", "123", None, None)],
        {"ok": True, "action": "delete_audience", "target": {"audience_id": "123"}, "result": {"success": True}},
    ),
    (
        audiences.add_audience_users,
        {"audience_id": "123", "schema": ["EMAIL"], "rows": [[RAW_EMAILS[0]]]},
        UPLOAD_ANSWERS,
        [("POST", "123/users", None, UPLOAD_DATA)],
        _upload_response("add_audience_users"),
    ),
    (
        audiences.remove_audience_users,
        {"audience_id": "123", "schema": ["EMAIL"], "rows": [[RAW_EMAILS[0]]]},
        UPLOAD_ANSWERS,
        [("DELETE", "123/users", None, UPLOAD_DATA)],
        _upload_response("remove_audience_users"),
    ),
    (
        experiments.create_lift_study,
        LIFT,
        _study_answers(RUNNING_STUDY),
        [("GET", "act_123", {"fields": "business"}, None), ("POST", "456/ad_studies", None, LIFT_DATA)],
        {"ok": True, "action": "create_lift_study", "target": {"account_id": "act_123", "business_id": "456"},
         "validation_only": False, "created": {"id": "777"}},
    ),
    (
        experiments.update_ad_study,
        {"study_id": "123", "name": "New name", "end_time": "2026-11-20T00:00:00Z"},
        _study_answers(RUNNING_STUDY),
        [
            ("GET", "123", {"fields": STUDY_READ}, None),
            ("POST", "123", None, {"name": "New name", "end_time": int(datetime(2026, 11, 20, tzinfo=timezone.utc).timestamp())}),
        ],
        {
            "ok": True, "action": "update_ad_study", "target": {"study_id": "123"},
            "previous": STUDY_PREVIOUS_RUNNING,
            "current": {"name": "New name", "end_time": "2026-11-20T00:00:00+00:00"},
        },
    ),
    (
        experiments.cancel_ad_study,
        {"study_id": "123"},
        _study_answers(RUNNING_STUDY),
        [("GET", "123", {"fields": STUDY_READ}, None), ("POST", "123", None, {"end_time": NOW_TS + 60})],
        {
            "ok": True, "action": "cancel_ad_study", "target": {"study_id": "123"},
            "previous": STUDY_PREVIOUS_RUNNING,
            "current": {"operation": "end_early", "end_time": "2026-11-12T12:01:00+00:00", "result": {"success": True}},
        },
    ),
    (
        experiments.cancel_ad_study,
        {"study_id": "123"},
        _study_answers(SCHEDULED_STUDY),
        [("GET", "123", {"fields": STUDY_READ}, None), ("DELETE", "123", None, None)],
        {
            "ok": True, "action": "cancel_ad_study", "target": {"study_id": "123"},
            "previous": {**STUDY_PREVIOUS_RUNNING, "state": "scheduled", "start_time": "2026-12-01T00:00:00+0000",
                         "end_time": "2026-12-20T00:00:00+0000"},
            "current": {"operation": "delete", "result": {"success": True}},
        },
    ),
]
OFF_IDS = [f"{case[0].__name__}-{index}" for index, case in enumerate(OFF_CASES)]


@pytest.mark.parametrize("dry_run", ["absent", False])
@pytest.mark.parametrize(("tool", "arguments", "answers", "requests", "response"), OFF_CASES, ids=OFF_IDS)
def test_off_means_off(monkeypatch, tool, arguments, answers, requests, response, dry_run) -> None:
    graph = CannedGraph(monkeypatch, answers)
    called = arguments if dry_run == "absent" else {**arguments, "dry_run": dry_run}
    assert run_tool(tool, called) == response
    assert [(call.method, call.endpoint, call.params, call.data) for call in graph.calls] == requests
    assert [(call.method, call.endpoint) for call in graph.http] == [(method, path) for method, path, *_ in requests]


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
def test_off_means_off_for_an_upload_of_several_batches(monkeypatch, tool) -> None:
    monkeypatch.setattr(audiences, "AUDIENCE_USERS_BATCH_SIZE", 2)
    graph = CannedGraph(monkeypatch, UPLOAD_ANSWERS)
    result = run_tool(tool, {"audience_id": "123", "schema": ["EMAIL"], "rows": _rows(5)})
    method = UPLOAD_METHOD[tool.__name__]
    assert [(call.method, call.endpoint) for call in graph.http] == [(method, "123/users")] * 3
    assert [call.data for call in graph.calls] == [
        {"payload": {"schema": ["EMAIL"], "data": [[HASHES[0]], [HASHES[1]]]},
         "session": {"session_id": SESSION_ID, "batch_seq": 1, "last_batch_flag": False, "estimated_num_total": 5}},
        {"payload": {"schema": ["EMAIL"], "data": [[HASHES[2]], [HASHES[3]]]},
         "session": {"session_id": SESSION_ID, "batch_seq": 2, "last_batch_flag": False, "estimated_num_total": 5}},
        {"payload": {"schema": ["EMAIL"], "data": [[HASHES[4]]]},
         "session": {"session_id": SESSION_ID, "batch_seq": 3, "last_batch_flag": True, "estimated_num_total": 5}},
    ]
    assert result["rows_sent"] == 5 and result["session"]["batches"] == 3
    assert "dry_run" not in result and "upload" not in result


# --- Test 6: an argument the tool refuses is refused the same way under dry_run ------------

ERROR_CASES = [
    (audiences.create_custom_audience, {"account_id": "123", "name": "Site", "subtype": "WEBSITE", "is_value_based": True}, {}, ValidationError),
    (audiences.create_custom_audience, {"account_id": "123", "name": "List", "audience_labels": ["person@example.com"]}, {}, ValidationError),
    (audiences.create_custom_audience, {"account_id": "123", "name": "List", "params": {"name": "Other"}}, {}, ValidationError),
    (audiences.create_lookalike_audience, {"account_id": "123", "name": "LAL", "origin_audience_id": "321"}, {}, ValidationError),
    (audiences.create_lookalike_audience, {"account_id": "123", "name": "LAL", "origin_audience_id": "321", "country": "US", "ratio": 2.0}, {}, ValidationError),
    (audiences.update_custom_audience, {"audience_id": "123"}, {}, ValidationError),
    (audiences.update_custom_audience, {"audience_id": "123", "rule": "not json"}, {}, ValidationError),
    (audiences.update_custom_audience, {"audience_id": "123", "name": "New"}, {"GET 123": Reply(404, {})}, NotFoundError),
    (audiences.delete_audience, {"audience_id": "123"}, {"GET 123": Reply(404, {}), "DELETE 123": Reply(404, {})}, NotFoundError),
    (audiences.add_audience_users, {"audience_id": "123", "schema": ["EMAIL"]}, {}, ValidationError),
    (audiences.add_audience_users, {"audience_id": "123", "schema": ["EMAIL"], "rows": [[RAW_EMAILS[0]]], "pre_hashed": True}, {}, ValidationError),
    (audiences.add_audience_users, {"audience_id": "123", "schema": ["NOT_A_KEY"], "rows": [[RAW_EMAILS[0]]]}, {}, ValidationError),
    (audiences.remove_audience_users, {"audience_id": "123", "schema": ["EMAIL"], "rows": [["not an email"]]}, {}, ValidationError),
    (audiences.remove_audience_users, {"audience_id": " ", "schema": ["EMAIL"], "rows": [[RAW_EMAILS[0]]]}, {}, ValidationError),
    (experiments.create_lift_study, {**LIFT, "start_time": "2026-11-01T00:00:00Z"}, {}, ValidationError),
    (experiments.create_lift_study, {**LIFT, "objectives": []}, {}, ValidationError),
    (experiments.create_lift_study, LIFT, {"GET act_123": {"id": "act_999", "business": {"id": "456"}}}, ValidationError),
    (experiments.create_lift_study, LIFT, {"GET act_123": {"id": "act_123"}}, ValidationError),
    (experiments.update_ad_study, {"study_id": "123"}, {}, ValidationError),
    (experiments.update_ad_study, {"study_id": "123", "start_time": "2026-12-02T00:00:00Z"}, _study_answers(RUNNING_STUDY), ValidationError),
    (experiments.update_ad_study, {"study_id": "123", "end_time": "2026-11-20T00:00:00Z"}, _study_answers({**RUNNING_STUDY, "id": "999"}), MetaApiError),
    (experiments.cancel_ad_study, {"study_id": " "}, {}, ValidationError),
    (experiments.cancel_ad_study, {"study_id": "123"}, _study_answers({**RUNNING_STUDY, "id": "999"}), MetaApiError),
    (experiments.cancel_ad_study, {"study_id": "123"}, {"GET 123": Reply(404, {})}, NotFoundError),
]


@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "error"), ERROR_CASES, ids=[f"{case[0].__name__}-{index}" for index, case in enumerate(ERROR_CASES)]
)
def test_a_refused_argument_is_refused_the_same_way_in_a_rehearsal(monkeypatch, tool, arguments, answers, error) -> None:
    real_graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(error) as real:
        run_tool(tool, arguments)
    if tool is not audiences.delete_audience:
        assert real_graph.change_calls() == [], "the real call is refused before its change request"
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(error) as rehearsed:
        run_tool(tool, {**arguments, "dry_run": True})
    assert str(rehearsed.value) == str(real.value)
    graph.assert_nothing_left()
    assert_no_secrets(str(rehearsed.value), *RAW_EMAILS, *HASHES)


# --- Test 8: no secret in any rehearsal -----------------------------------------------------


@pytest.mark.parametrize(("tool", "arguments", "answers"), CASES, ids=CASE_IDS)
def test_no_token_or_appsecret_proof_in_any_rehearsal(monkeypatch, tool, arguments, answers) -> None:
    monkeypatch.setenv("META_APP_SECRET", "test-app-secret")
    reload_settings()
    graph = CannedGraph(monkeypatch, answers)
    rehearsal = run_tool(tool, {**arguments, "dry_run": True})
    proofs = [call.params["appsecret_proof"] for call in graph.http]
    reads = [call for call in graph.calls if not call.is_change]
    assert len(proofs) == len(reads), "every read the rehearsal made carries the proof, so the setting is live"
    assert_no_secrets(rehearsal, "test-app-secret", *proofs)


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
@pytest.mark.parametrize("pre_hashed", [False, True])
def test_no_row_or_hash_in_an_upload_rehearsal(monkeypatch, tool, pre_hashed) -> None:
    monkeypatch.setenv("META_APP_SECRET", "test-app-secret")
    reload_settings()
    monkeypatch.setattr(audiences, "AUDIENCE_USERS_BATCH_SIZE", 2)
    rows = [[value] for value in (HASHES if pre_hashed else RAW_EMAILS)]
    CannedGraph(monkeypatch, UPLOAD_ANSWERS)
    rehearsal = run_tool(tool, {"audience_id": "123", "schema": ["EMAIL"], "rows": rows, "pre_hashed": pre_hashed, "dry_run": True})
    assert rehearsal["dry_run"] is True and rehearsal["upload"]["batches"] == 3
    assert_no_secrets(rehearsal, "test-app-secret", *HASHES, *RAW_EMAILS, *[email.lower() for email in RAW_EMAILS])


# --- The upload tools' registration and argument privacy ------------------------------------


def _rendered_chain(error: BaseException) -> str:
    parts: list[str] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        parts += [str(current), repr(current)]
        pending += [current.__cause__, current.__context__]
    return "\n".join(parts)


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
def test_upload_tool_is_registered_from_the_rehearsable_function(tool) -> None:
    registered = REGISTERED[tool.__name__]
    assert registered.fn is tool and tool.__rehearsable__ is True
    assert registered.parameters["required"] == ["audience_id", "schema"]
    assert registered.parameters["properties"]["dry_run"] == {"default": False, "type": "boolean"}


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
def test_upload_rehearsal_through_the_server_matches_a_direct_call(monkeypatch, tool) -> None:
    arguments = {"audience_id": "123", "schema": ["EMAIL"], "rows": _rows(2), "dry_run": True}
    graph = CannedGraph(monkeypatch, UPLOAD_ANSWERS)
    direct = run_tool(tool, arguments)
    server_direct = asyncio.run(mcp_server.call_tool(tool.__name__, arguments)).structured_content
    server_routed = asyncio.run(
        mcp_server.call_tool("call_tool", {"name": tool.__name__, "arguments": arguments})
    ).structured_content
    assert server_direct == direct == server_routed
    assert direct["dry_run"] is True
    graph.assert_nothing_left()
    assert_no_secrets(direct, *HASHES, *RAW_EMAILS)


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
def test_upload_real_call_through_the_server_still_sends(monkeypatch, tool) -> None:
    graph = CannedGraph(monkeypatch, UPLOAD_ANSWERS)
    result = asyncio.run(mcp_server.call_tool(
        tool.__name__, {"audience_id": "123", "schema": "EMAIL", "rows": [[RAW_EMAILS[0]]], "pre_hashed": "false"},
    )).structured_content
    assert result == _upload_response(tool.__name__)
    assert [(call.method, call.endpoint) for call in graph.http] == [(UPLOAD_METHOD[tool.__name__], "123/users")]


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
@pytest.mark.parametrize("routed", [False, True], ids=["direct", "call_tool_proxy"])
def test_upload_rehearsal_is_refused_in_read_only_mode(monkeypatch, tool, routed) -> None:
    monkeypatch.setenv("META_READ_ONLY", "true")
    reload_settings()
    graph = CannedGraph(monkeypatch, UPLOAD_ANSWERS)
    arguments = {"audience_id": "123", "schema": ["EMAIL"], "rows": _rows(1), "dry_run": True}
    name, called = ("call_tool", {"name": tool.__name__, "arguments": arguments}) if routed else (tool.__name__, arguments)
    with pytest.raises(ToolError, match="META_READ_ONLY"):
        asyncio.run(mcp_server.call_tool(name, called))
    assert graph.calls == [] and graph.http == []


@pytest.mark.parametrize("tool", UPLOAD_TOOLS, ids=lambda tool: tool.__name__)
@pytest.mark.parametrize("routed", [False, True], ids=["direct", "call_tool_proxy"])
@pytest.mark.parametrize(
    "extra",
    [{"dry_run": "rehearse"}, {"dry_run": True, "MISPLACED": "misplaced-column"}, {"dry_run": True, "audience_id": None}],
    ids=["bad-dry-run", "unknown-argument", "missing-audience-id"],
)
def test_upload_argument_errors_with_dry_run_never_echo_a_value(monkeypatch, caplog, tool, routed, extra) -> None:
    caplog.set_level(logging.DEBUG)
    raw = "synthetic.private.customer@example.invalid"
    arguments = {"audience_id": "123", "schema": ["EMAIL"], "rows": [[raw]], **extra}
    if "MISPLACED" in arguments:
        # A customer value arriving as an argument name is counted, never quoted.
        arguments[raw] = arguments.pop("MISPLACED")
    graph = CannedGraph(monkeypatch, UPLOAD_ANSWERS)
    name, called = ("call_tool", {"name": tool.__name__, "arguments": arguments}) if routed else (tool.__name__, arguments)
    with pytest.raises((ToolError, ValidationError)) as info:
        asyncio.run(mcp_server.call_tool(name, called))
    rendered = _rendered_chain(info.value)
    assert raw not in rendered and _sha(raw) not in rendered
    assert raw not in caplog.text and _sha(raw) not in caplog.text
    for record in caplog.records:
        assert raw not in record.getMessage() and raw not in repr(record.args)
    assert [call for call in graph.http if call.method != "GET"] == []


# --- The input schema and the description ----------------------------------------------------

TOOL_NAMES = [
    "add_audience_users",
    "create_custom_audience",
    "create_lookalike_audience",
    "delete_audience",
    "remove_audience_users",
    "update_custom_audience",
    "cancel_ad_study",
    "create_lift_study",
    "update_ad_study",
]
# Each tool's schema at commit 63bdc94, before this change: parameters in order, required,
# defaults. tests/fixtures/master_tool_contract.json predates named parameters added to two of
# these tools, and five of them altogether, so it is not used here.
CONTRACT_BEFORE = {
    "create_custom_audience": {
        "parameters": ["account_id", "name", "subtype", "description", "customer_file_source", "retention_days",
                       "rule", "prefill", "params", "is_value_based", "audience_labels"],
        "required": ["account_id", "name"],
        "defaults": {"subtype": "CUSTOM", "description": None, "customer_file_source": None, "retention_days": None,
                     "rule": None, "prefill": False, "params": None, "is_value_based": None, "audience_labels": None},
    },
    "create_lookalike_audience": {
        "parameters": ["account_id", "name", "origin_audience_id", "country", "countries", "ratio", "starting_ratio",
                       "lookalike_type", "description", "params"],
        "required": ["account_id", "name", "origin_audience_id"],
        "defaults": {"country": None, "countries": None, "ratio": None, "starting_ratio": None, "lookalike_type": None,
                     "description": None, "params": None},
    },
    "delete_audience": {"parameters": ["audience_id"], "required": ["audience_id"], "defaults": {}},
    "update_custom_audience": {
        "parameters": ["audience_id", "name", "description", "retention_days", "customer_file_source", "params", "rule",
                       "audience_labels"],
        "required": ["audience_id"],
        "defaults": {"name": None, "description": None, "retention_days": None, "customer_file_source": None,
                     "params": None, "rule": None, "audience_labels": None},
    },
    "add_audience_users": {
        "parameters": ["audience_id", "schema", "file_path", "rows", "pre_hashed"],
        "required": ["audience_id", "schema"],
        "defaults": {"file_path": None, "rows": None, "pre_hashed": False},
    },
    "remove_audience_users": {
        "parameters": ["audience_id", "schema", "file_path", "rows", "pre_hashed"],
        "required": ["audience_id", "schema"],
        "defaults": {"file_path": None, "rows": None, "pre_hashed": False},
    },
    "cancel_ad_study": {"parameters": ["study_id"], "required": ["study_id"], "defaults": {}},
    "create_lift_study": {
        "parameters": ["account_id", "name", "cells", "objectives", "start_time", "end_time", "business_id",
                       "description", "observation_end_time", "params"],
        "required": ["account_id", "name", "cells", "objectives", "start_time", "end_time"],
        "defaults": {"business_id": None, "description": None, "observation_end_time": None, "params": None},
    },
    "update_ad_study": {
        "parameters": ["study_id", "name", "description", "start_time", "end_time", "params"],
        "required": ["study_id"],
        "defaults": {"name": None, "description": None, "start_time": None, "end_time": None, "params": None},
    },
}
MODULES = {name: experiments if name in ("cancel_ad_study", "create_lift_study", "update_ad_study") else audiences for name in TOOL_NAMES}


@pytest.mark.parametrize("name", TOOL_NAMES)
def test_schema_shows_dry_run_as_optional_boolean_and_other_parameters_unchanged(name) -> None:
    tool = REGISTERED[name]
    properties = tool.parameters["properties"]
    assert properties["dry_run"] == {"default": False, "type": "boolean"}
    assert "dry_run" not in tool.parameters["required"]
    assert list(properties)[-1] == "dry_run"
    before = CONTRACT_BEFORE[name]
    assert list(properties)[:-1] == before["parameters"]
    assert set(tool.parameters["required"]) == set(before["required"])
    defaults = {key: value["default"] for key, value in properties.items() if "default" in value and key != "dry_run"}
    assert defaults == before["defaults"]
    function = getattr(MODULES[name], name)
    assert tool.fn is function and function.__rehearsable__ is True
    if name not in ("add_audience_users", "remove_audience_users"):
        # Registered by @mcp_server.tool(): the schema read from the decorated function is the
        # one read from the undecorated function.
        assert Tool.from_function(function).parameters == Tool.from_function(function.__wrapped__).parameters


def test_create_ab_test_keeps_its_own_dry_run() -> None:
    assert getattr(experiments.create_ab_test, "__rehearsable__", False) is False
    assert REGISTERED["create_ab_test"].description.rstrip().endswith("dry_run returns the request and sends nothing.")


@pytest.mark.parametrize(
    ("name", "sentence"),
    [
        ("delete_audience", "dry_run reads the object and deletes nothing."),
        *[(name, "dry_run returns what would be sent and sends nothing.") for name in TOOL_NAMES if name != "delete_audience"],
    ],
)
def test_description_states_what_dry_run_does(name, sentence) -> None:
    description = REGISTERED[name].description
    assert description.endswith(sentence)
    assert description[: -len(sentence)][-1].isspace()
