"""dry_run on delete_campaign and update_campaign (campaigns.py) and on the six creative tools.

The creative tools are create_ad_creative, delete_creative, setup_ab_test, update_ad_creative,
update_creative and upload_creative_asset (creatives.py). Covered here: design tests 2
(nothing leaves), 3 (the rehearsal is truthful), 4 (off means off), 6 (errors) and 8
(secrets); what each rehearsal attaches (previous and the fields that qualify it) and
states (later_requests); the description sentence; and the input schema.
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
    import inspect
    import json

    import pytest
    from fastmcp.tools import Tool

    from meta_ads_mcp.config import reload_settings
    from meta_ads_mcp.coordinator import mcp_server
    from meta_ads_mcp.errors import MetaAdsError, MetaApiError, ValidationError
    from meta_ads_mcp.tools import campaigns, creatives

pytestmark = pytest.mark.usefixtures("no_http")

REGISTERED = {tool.name: tool for tool in mcp_server.local_provider._components.values() if hasattr(tool, "fn")}
CODE = "".join(["Synthetic", "Partner", "Code", "_", "dr-77"])  # a made-up Partnership Ad code
CODE_SHOWN = creatives.PARTNERSHIP_CODE_SHOWN
IMAGE_BYTES = b"\x89PNG-synthetic-image-bytes-for-a-dry-run-test"


@pytest.fixture(autouse=True)
def writable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("META_READ_ONLY", raising=False)
    reload_settings()


def _fields_of(call) -> list[str]:
    return (call.params or {}).get("fields", "").split(",")


def _reads(stored: dict):
    """A read of the object that returns only the fields it asks for (and id)."""

    def answer(call):
        fields = _fields_of(call)
        return {key: value for key, value in stored.items() if key in fields or key == "id"}

    return answer


# ---------------------------------------------------------------------------
# Canned answers.

CAMPAIGN = {
    "id": "123",
    "account_id": "1",
    "name": "Spring",
    "status": "PAUSED",
    "effective_status": "ACTIVE",
    "objective": "OUTCOME_TRAFFIC",
    "daily_budget": "5000",
    "spend_cap": "20000",
    "start_time": "2026-12-01T00:00:00+0000",
    "stop_time": "2027-01-15T00:00:00+0000",
    "adlabels": [{"id": "11", "name": "spring"}],
}


def campaign_answers(stored: dict = CAMPAIGN, currency: str = "USD") -> dict:
    return {
        "GET 123": _reads(stored),
        "GET act_1": {"id": "act_1", "currency": currency},
        "POST 123": {"success": True},
        "DELETE 123": {"success": True},
    }


NO_MONEY = {key: value for key, value in CAMPAIGN.items() if key not in ("daily_budget", "spend_cap")}
NO_SPEND_CAP = {key: value for key, value in CAMPAIGN.items() if key != "spend_cap"}
LABELS_PAGED = {**CAMPAIGN, "adlabels": {"data": [{"id": "11", "name": "spring"}], "paging": {"next": "page-2"}}}

CREATIVE = {
    "id": "123",
    "name": "Spring creative",
    "title": "Spring",
    "body": "Fresh",
    "status": "ACTIVE",
    "adlabels": {"data": [{"id": "11", "name": "spring"}, {"id": "12", "name": "sale"}]},
}


def creative_answers(stored: dict = CREATIVE) -> dict:
    return {
        "GET 123": stored,
        "POST 123": {"success": True},
        "POST 123/adlabels": {"success": True},
        "DELETE 123": {"success": True},
    }


CREATIVE_LABELS_PAGED = {**CREATIVE, "adlabels": {**CREATIVE["adlabels"], "paging": {"next": "page-2"}}}
AD_ANSWERS = {"GET 123": {"id": "123", "creative": {"id": "777"}}, "POST 123": {"success": True}}
AD_ANSWERS_PLAIN_ID = {"GET 123": {"id": "123", "creative": "777"}, "POST 123": {"success": True}}
CREATE_ANSWERS = {"POST act_123/adcreatives": {"id": "555"}}
STUDY_ANSWERS = {"POST 123/ad_studies": {"id": "999"}}
IMAGE_ANSWERS = {"POST act_123/adimages": {"images": {"hero.png": {"hash": "abc", "url": "https://example.com/i.png"}}}}

STORY = {"page_id": "1", "link_data": {"link": "https://example.com/spring", "message": "Hi"}}
FEED = {"images": [{"hash": "abc"}], "bodies": [{"text": "Fresh"}], "titles": [{"text": "Spring"}]}


@pytest.fixture
def image(tmp_path):
    """An image file in the upload folder (tests/conftest.py sets META_UPLOAD_DIR to tmp_path)."""
    path = tmp_path / "hero.png"
    path.write_bytes(IMAGE_BYTES)
    return path


def _codes_shown(shown: dict) -> dict:
    """would_send as a rehearsal shows it: every Partnership Ad code replaced (keeps_call_secrets)."""
    return json.loads(json.dumps(shown).replace(CODE, CODE_SHOWN))


# ---------------------------------------------------------------------------
# Every argument combination checked: (tool, arguments, answers, show, change requests the real call sends).
# show is applied to the real call's first request before it is compared with would_send.

CASES = [
    (campaigns.delete_campaign, {"campaign_id": "123"}, campaign_answers(), None, 1),
    # update_campaign: the read decides whether the currency is read and which stored values are read.
    (campaigns.update_campaign, {"campaign_id": "123", "name": "Summer"}, campaign_answers(), None, 1),
    (campaigns.update_campaign, {"campaign_id": "123", "name": "Summer"}, campaign_answers(NO_MONEY), None, 1),
    (campaigns.update_campaign, {"campaign_id": "123", "status": "ACTIVE", "daily_budget": 20}, campaign_answers(), None, 1),
    (campaigns.update_campaign, {"campaign_id": "123", "lifetime_budget": 7500}, campaign_answers(currency="JPY"), None, 1),
    (campaigns.update_campaign, {"campaign_id": "123", "spend_cap": 150}, campaign_answers(), None, 1),
    (campaigns.update_campaign, {"campaign_id": "123", "spend_cap": 150}, campaign_answers(NO_SPEND_CAP), None, 1),
    (campaigns.update_campaign, {"campaign_id": "123", "start_time": "2026-12-05T00:00:00+00:00"}, campaign_answers(), None, 1),
    (
        campaigns.update_campaign,
        {"campaign_id": "123", "start_time": "2026-12-05T00:00:00+00:00", "stop_time": "2027-02-01T00:00:00+00:00"},
        campaign_answers(),
        None,
        1,
    ),
    (campaigns.update_campaign, {"campaign_id": "123", "adlabels": [{"name": "summer"}]}, campaign_answers(), None, 1),
    (campaigns.update_campaign, {"campaign_id": "123", "adlabels": []}, campaign_answers(LABELS_PAGED), None, 1),
    (
        campaigns.update_campaign,
        {"campaign_id": "123", "objective": "OUTCOME_SALES", "params": {"bid_strategy": "COST_CAP"}},
        campaign_answers(),
        None,
        1,
    ),
    # create_ad_creative: one create request; its payload depends on which inputs are given.
    (creatives.create_ad_creative, {"account_id": "123", "name": "New", "object_story_spec": STORY}, CREATE_ANSWERS, None, 1),
    (
        creatives.create_ad_creative,
        {
            "account_id": "act_123",
            "name": "New",
            "asset_feed_spec": FEED,
            "title": "Spring",
            "body": "Fresh",
            "image_hash": "abc",
            "degrees_of_freedom_spec": {"creative_features_spec": {"standard_enhancements": {"enroll_status": "OPT_OUT"}}},
            "params": {"url_tags": "utm_source=meta"},
        },
        CREATE_ANSWERS,
        None,
        1,
    ),
    (
        creatives.create_ad_creative,
        {
            "account_id": "123",
            "name": "Partnership",
            "object_story_spec": STORY,
            "params": {"branded_content": {"instagram_boost_post_access_token": CODE}},
        },
        CREATE_ANSWERS,
        _codes_shown,
        1,
    ),
    (creatives.delete_creative, {"creative_id": "123"}, creative_answers(), None, 1),
    # setup_ab_test: one create request.
    (creatives.setup_ab_test, {"owner_id": "123", "name": "Test"}, STUDY_ANSWERS, None, 1),
    (
        creatives.setup_ab_test,
        {"owner_id": "123", "name": "Test", "params": {"creative_test_config": {"daily_budget": 15000}}},
        STUDY_ANSWERS, None, 1,
    ),
    (
        creatives.setup_ab_test,
        {
            "owner_id": "123",
            "name": "Test",
            "description": "Two audiences",
            "ad_study_type": "SPLIT_TEST_V2",
            "cell_ids": ["1", "2"],
            "start_time": "1798761600",
            "end_time": "1801440000",
            "observation_type": "SINGLE_CELL_TEST",
            "confidence_level": 0.9,
            "hypothesis": "B wins",
            "params": {"objectives": [{"name": "Purchases", "type": "SALES"}]},
        },
        STUDY_ANSWERS,
        None,
        1,
    ),
    # update_ad_creative: one read, one update; the stored creative may be an object or a bare id.
    (creatives.update_ad_creative, {"ad_id": "123", "creative_id": "888"}, AD_ANSWERS, None, 1),
    (creatives.update_ad_creative, {"ad_id": " 123 ", "creative_id": " 888 "}, AD_ANSWERS_PLAIN_ID, None, 1),
    # update_creative: without labels, and with each label operation.
    (creatives.update_creative, {"creative_id": "123", "name": "New"}, creative_answers(), None, 1),
    (
        creatives.update_creative,
        {"creative_id": "123", "object_story_spec": STORY, "status": "PAUSED", "params": {"url_tags": "utm_source=meta"}},
        creative_answers(),
        None,
        1,
    ),
    (
        creatives.update_creative,
        {"creative_id": "123", "object_story_spec": {**STORY, "branded_content": {"facebook_boost_post_access_token": CODE}}},
        creative_answers(),
        _codes_shown,
        1,
    ),
    (creatives.update_creative, {"creative_id": "123", "adlabels": [{"name": "summer"}]}, creative_answers(), None, 1),
    (
        creatives.update_creative,
        {"creative_id": "123", "title": "Summer", "adlabels": [{"name": "sale"}], "adlabels_operation": "remove"},
        creative_answers(),
        None,
        1,
    ),
    (
        creatives.update_creative,
        {"creative_id": "123", "adlabels": [{"name": "autumn"}], "adlabels_operation": "add"},
        creative_answers(),
        None,
        1,
    ),
    (
        creatives.update_creative,
        {"creative_id": "123", "name": "New", "adlabels": [{"name": "autumn"}], "adlabels_operation": "ADD"},
        creative_answers(),
        None,
        2,
    ),
    (
        creatives.update_creative,
        {"creative_id": "123", "adlabels": [{"id": "13"}], "adlabels_operation": "add"},
        creative_answers(CREATIVE_LABELS_PAGED),
        None,
        1,
    ),
    # upload_creative_asset: a link, or a file (sent as its name and bytes).
    (creatives.upload_creative_asset, {"account_id": "123", "image_url": "https://example.com/hero.png"}, IMAGE_ANSWERS, None, 1),
    (
        creatives.upload_creative_asset,
        {"account_id": "act_123", "image_url": "https://example.com/hero.png", "name": "Hero"},
        IMAGE_ANSWERS,
        None,
        1,
    ),
    (creatives.upload_creative_asset, {"account_id": "123", "file_path": "hero.png"}, IMAGE_ANSWERS, None, 1),
    (creatives.upload_creative_asset, {"account_id": "123", "file_path": "hero.png", "name": "Hero"}, IMAGE_ANSWERS, None, 1),
]
CASE_IDS = [f"{case[0].__name__}-{index}" for index, case in enumerate(CASES)]
DELETE_TOOLS = (campaigns.delete_campaign, creatives.delete_creative)


# Tests 2 and 3: nothing leaves, and would_send is the first request the real call sends.


@pytest.mark.parametrize(("tool", "arguments", "answers", "show", "changes"), CASES, ids=CASE_IDS)
def test_rehearsal_sends_nothing_and_is_truthful(monkeypatch, image, tool, arguments, answers, show, changes) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers, show=show)
    assert len(check.real.change_calls()) == changes
    assert "requests" not in check.rehearsal, "a rehearsal stops at the first change request"
    real_reads = [(call.endpoint, call.params) for call in check.real.calls if not call.is_change]
    first_change = next(index for index, call in enumerate(check.real.calls) if call.is_change)
    reads_before_change = [(call.endpoint, call.params) for call in check.real.calls[:first_change]]
    rehearsal_reads = [(call.endpoint, call.params) for call in check.rehearsed.calls if not call.is_change]
    if tool in DELETE_TOOLS:
        # The real delete reads nothing; the rehearsal reads the object once.
        assert real_reads == [] and len(rehearsal_reads) == 1
    else:
        # The rehearsal makes the reads the real call makes before its first change, and no other.
        assert rehearsal_reads == reads_before_change
    if tool is not creatives.update_creative:
        assert "later_requests" not in check.rehearsal


# What each rehearsal attaches, and states.


def _message(tool) -> str:
    return f"Nothing was changed at Meta. would_send is the first change request {tool.__name__} would send for these arguments."


@pytest.mark.parametrize(
    ("tool", "id_name", "answers", "fields", "previous"),
    [
        (
            campaigns.delete_campaign,
            "campaign_id",
            campaign_answers(),
            "id,name,status,effective_status,account_id",
            {"id": "123", "name": "Spring", "status": "PAUSED", "effective_status": "ACTIVE", "account_id": "1"},
        ),
        (
            creatives.delete_creative,
            "creative_id",
            {**creative_answers(), "GET 123": _reads(CREATIVE)},
            "id,name,status",
            {"id": "123", "name": "Spring creative", "status": "ACTIVE"},
        ),
    ],
)
def test_delete_rehearsal_reads_the_object_and_the_real_delete_reads_nothing(
    monkeypatch, tool, id_name, answers, fields, previous
) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, {id_name: "123"}, answers)
    assert check.rehearsal == {
        "ok": True,
        "action": tool.__name__,
        "dry_run": True,
        "sent": False,
        "would_send": {"method": "DELETE", "path": "123", "data": {}},
        "previous": previous,
        "message": _message(tool),
    }
    assert [(call.method, call.endpoint, call.params) for call in check.rehearsed.calls] == [
        ("GET", "123", {"fields": fields}),
        ("DELETE", "123", None),
    ]
    assert [(call.method, call.endpoint) for call in check.real.calls] == [("DELETE", "123")]


def test_delete_preview_fields_are_ones_the_matching_get_tool_already_requests() -> None:
    from meta_ads_mcp.tools.discovery import CAMPAIGN_FIELDS

    assert set(campaigns._DELETE_PREVIEW_FIELDS) <= set(CAMPAIGN_FIELDS)
    assert set(creatives._CREATIVE_DELETE_PREVIEW_FIELDS) <= set(creatives.CREATIVE_FIELDS)


UPDATE_CAMPAIGN_CASES = [case for case in CASES if case[0] is campaigns.update_campaign]
QUALIFIERS = ("previous_unavailable", "previous_incomplete")


@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "show", "changes"),
    UPDATE_CAMPAIGN_CASES,
    ids=[f"update_campaign-{index}" for index in range(len(UPDATE_CAMPAIGN_CASES))],
)
def test_update_campaign_rehearsal_attaches_previous_in_the_real_response_form(
    monkeypatch, tool, arguments, answers, show, changes
) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers)
    assert check.rehearsal["previous"] == check.real_result["previous"]
    for key in QUALIFIERS:
        assert check.rehearsal.get(key) == check.real_result.get(key)
    # The real call's read-back of the schedule comes after the update: a rehearsal makes no such read.
    assert "stored_schedule" not in check.rehearsal
    expected_keys = {"ok", "action", "dry_run", "sent", "would_send", "previous", "message"}
    expected_keys |= {key for key in QUALIFIERS if key in check.real_result}
    amounts = {"daily_budget", "lifetime_budget", "spend_cap"}
    if amounts & set(arguments) or any(check.rehearsal["previous"].get(key) is not None for key in amounts):
        expected_keys.add("money_units")
    assert set(check.rehearsal) == expected_keys


def test_update_campaign_rehearsal_exact_response(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch,
        campaigns.update_campaign,
        {"campaign_id": "123", "name": "Summer", "spend_cap": 150},
        campaign_answers(NO_SPEND_CAP),
    )
    assert check.rehearsal == {
        "ok": True,
        "action": "update_campaign",
        "dry_run": True,
        "sent": False,
        "would_send": {"method": "POST", "path": "123", "data": {"name": "Summer", "spend_cap": 15000}},
        "previous": {
            "name": "Spring",
            "status": "PAUSED",
            "objective": "OUTCOME_TRAFFIC",
            "daily_budget": 50.0,
            "lifetime_budget": None,
            "spend_cap": None,
        },
        "previous_unavailable": {"spend_cap": "Meta returned no value for it; it may not have been set."},
        "money_units": "amounts in previous are in USD; amounts in would_send are in the minor units Meta takes, "
        "so 12.50 is sent as 1250",
        "message": _message(campaigns.update_campaign),
    }


@pytest.mark.parametrize("stored", [CAMPAIGN, NO_MONEY], ids=["campaign budget", "no campaign budget"])
@pytest.mark.parametrize(
    "params",
    [
        {"adset_budgets": [{"adset_id": "2", "daily_budget": 1500}, {"adset_id": "3", "daily_budget": 2000}]},
        {"bid_strategy": "COST_CAP", "adset_bid_amounts": {"2": 1500, "3": 2000}},
    ],
)
def test_update_campaign_rehearsal_states_units_for_amounts_given_in_params(monkeypatch, params, stored) -> None:
    """Moving a 50.0 budget to two ad sets as 1500 and 2000 is a cut, to 15.00 and 20.00."""
    check = assert_rehearsal_is_truthful(
        monkeypatch, campaigns.update_campaign, {"campaign_id": "123", "params": params}, campaign_answers(stored)
    )
    assert check.rehearsal["previous"]["daily_budget"] == (50.0 if stored is CAMPAIGN else None)
    assert check.rehearsal["would_send"]["data"] == params
    assert "12.50 is sent as 1250" in check.rehearsal["money_units"]


def test_update_campaign_rehearsal_shows_an_incomplete_label_read(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, campaigns.update_campaign, {"campaign_id": "123", "adlabels": []}, campaign_answers(LABELS_PAGED)
    )
    assert check.rehearsal["previous"]["adlabels"] == [{"id": "11", "name": "spring"}]
    assert check.rehearsal["previous_incomplete"] == {"adlabels": campaigns.ADLABELS_PREVIOUS_INCOMPLETE}
    assert check.rehearsal["would_send"]["data"] == {"adlabels": []}


@pytest.mark.parametrize(
    ("answers", "previous"),
    [(AD_ANSWERS, {"creative_id": "777"}), (AD_ANSWERS_PLAIN_ID, {"creative_id": "777"})],
)
def test_update_ad_creative_rehearsal_attaches_the_creative_it_replaces(monkeypatch, answers, previous) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, creatives.update_ad_creative, {"ad_id": "123", "creative_id": "888"}, answers
    )
    assert check.rehearsal == {
        "ok": True,
        "action": "update_ad_creative",
        "dry_run": True,
        "sent": False,
        "would_send": {"method": "POST", "path": "123", "data": {"creative": {"creative_id": "888"}}},
        "previous": previous,
        "message": _message(creatives.update_ad_creative),
    }
    assert check.rehearsal["previous"] == check.real_result["previous"]


UPDATE_CREATIVE_LATER = (
    "Only when adlabels_operation is add and other fields are given too, even with the values they already "
    "have: after this update, a second request, POST <creative_id>/adlabels with the labels to add, follows. "
    "In every other case this is the only change request."
)
UPDATE_CREATIVE_CASES = [case for case in CASES if case[0] is creatives.update_creative]


@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "show", "changes"),
    UPDATE_CREATIVE_CASES,
    ids=[f"update_creative-{index}" for index in range(len(UPDATE_CREATIVE_CASES))],
)
def test_update_creative_rehearsal_attaches_previous_and_states_later_requests(
    monkeypatch, tool, arguments, answers, show, changes
) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers, show=show)
    assert check.rehearsal["later_requests"] == UPDATE_CREATIVE_LATER
    assert check.rehearsal["previous"] == check.real_result["previous"]
    for key in ("adlabels_read_complete", "adlabels_note"):
        assert check.rehearsal.get(key) == check.real_result.get(key)
    if changes == 2:
        # The case later_requests describes: the update, then the labels added on the adlabels edge.
        assert [(call.method, call.endpoint, call.data) for call in check.real.change_calls()] == [
            ("POST", "123", {"name": "New"}),
            ("POST", "123/adlabels", {"adlabels": [{"name": "autumn"}]}),
        ]


def test_update_creative_rehearsal_exact_responses(monkeypatch) -> None:
    plain = assert_rehearsal_is_truthful(
        monkeypatch, creatives.update_creative, {"creative_id": "123", "name": "New"}, creative_answers()
    )
    assert plain.rehearsal == {
        "ok": True,
        "action": "update_creative",
        "dry_run": True,
        "sent": False,
        "would_send": {"method": "POST", "path": "123", "data": {"name": "New"}},
        "previous": {"name": "Spring creative", "title": "Spring", "body": "Fresh", "status": "ACTIVE"},
        "later_requests": UPDATE_CREATIVE_LATER,
        "message": _message(creatives.update_creative),
    }
    labels_only = assert_rehearsal_is_truthful(
        monkeypatch,
        creatives.update_creative,
        {"creative_id": "123", "adlabels": [{"id": "13"}], "adlabels_operation": "add"},
        creative_answers(CREATIVE_LABELS_PAGED),
    )
    assert labels_only.rehearsal == {
        "ok": True,
        "action": "update_creative",
        "dry_run": True,
        "sent": False,
        "would_send": {"method": "POST", "path": "123/adlabels", "data": {"adlabels": [{"id": "13"}]}},
        "previous": {
            "name": "Spring creative",
            "title": "Spring",
            "body": "Fresh",
            "status": "ACTIVE",
            "adlabels": [{"id": "11", "name": "spring"}, {"id": "12", "name": "sale"}],
        },
        "adlabels_read_complete": False,
        "adlabels_note": (
            "Only the first 100 labels could be read, so previous.adlabels is partial; the add only adds labels, "
            "so the full resulting set is not known."
        ),
        "later_requests": UPDATE_CREATIVE_LATER,
        "message": _message(creatives.update_creative),
    }


@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "would_send"),
    [
        (
            creatives.create_ad_creative,
            {"account_id": "123", "name": "New", "object_story_spec": STORY},
            CREATE_ANSWERS,
            {"method": "POST", "path": "act_123/adcreatives", "data": {"name": "New", "object_story_spec": STORY}},
        ),
        (
            creatives.setup_ab_test,
            {"owner_id": "123", "name": "Test", "cell_ids": ["1", "2"]},
            STUDY_ANSWERS,
            {"method": "POST", "path": "123/ad_studies", "data": {"name": "Test", "type": "SPLIT_TEST_V2", "cell_ids": ["1", "2"]}},
        ),
        (
            creatives.upload_creative_asset,
            {"account_id": "123", "image_url": "https://example.com/hero.png", "name": "Hero"},
            IMAGE_ANSWERS,
            {"method": "POST", "path": "act_123/adimages", "data": {"url": "https://example.com/hero.png", "name": "Hero"}},
        ),
        (
            creatives.upload_creative_asset,
            {"account_id": "123", "file_path": "hero.png"},
            IMAGE_ANSWERS,
            {
                "method": "POST",
                "path": "act_123/adimages",
                "data": {},
                "files": {"filename": {"file_name": "hero.png", "size_bytes": len(IMAGE_BYTES)}},
            },
        ),
    ],
    ids=["create_ad_creative", "setup_ab_test", "upload-link", "upload-file"],
)
def test_create_tools_read_nothing_and_attach_nothing(monkeypatch, image, tool, arguments, answers, would_send) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers)
    assert check.rehearsal == {
        "ok": True,
        "action": tool.__name__,
        "dry_run": True,
        "sent": False,
        "would_send": would_send,
        "message": _message(tool),
    }
    assert [call.method for call in check.rehearsed.calls] == ["POST"]


# Test 4: off means off. The requests and responses below are what these tools sent and
# returned at commit 63bdc94, before dry_run was added (checked against that code).

CREATIVE_READ = ",".join(creatives.CREATIVE_FIELDS)
CREATIVE_LABEL_READ = CREATIVE_READ + "," + creatives.ADLABEL_READ_FIELD
CAMPAIGN_READ = "id,account_id,name,status,objective,daily_budget,lifetime_budget"
CURRENCY_READ = ("GET", "act_1", {"fields": "currency"}, None)
PREVIOUS_CREATIVE = {"name": "Spring creative", "title": "Spring", "body": "Fresh", "status": "ACTIVE"}
CREATIVE_LABELS = [{"id": "11", "name": "spring"}, {"id": "12", "name": "sale"}]

OFF_CASES = [
    (
        campaigns.delete_campaign,
        {"campaign_id": "123"},
        campaign_answers(),
        [("DELETE", "123", None, None)],
        {"ok": True, "action": "delete_campaign", "target": {"campaign_id": "123"}, "result": {"success": True}},
    ),
    (
        campaigns.update_campaign,
        {"campaign_id": "123", "name": "Summer", "daily_budget": 20},
        campaign_answers(),
        [("GET", "123", {"fields": CAMPAIGN_READ}, None), CURRENCY_READ, ("POST", "123", None, {"name": "Summer", "daily_budget": 2000})],
        {
            "ok": True,
            "action": "update_campaign",
            "target": {"campaign_id": "123"},
            "previous": {"name": "Spring", "status": "PAUSED", "objective": "OUTCOME_TRAFFIC", "daily_budget": 50.0, "lifetime_budget": None},
            "current": {"name": "Summer", "daily_budget": 20},
        },
    ),
    (
        campaigns.update_campaign,
        {"campaign_id": "123", "stop_time": "2027-01-15T00:00:00+00:00"},
        campaign_answers(),
        [
            ("GET", "123", {"fields": CAMPAIGN_READ + ",stop_time,start_time"}, None),
            CURRENCY_READ,
            ("POST", "123", None, {"stop_time": "2027-01-15T00:00:00+00:00"}),
            ("GET", "123", {"fields": "start_time,stop_time"}, None),
        ],
        {
            "ok": True,
            "action": "update_campaign",
            "target": {"campaign_id": "123"},
            "previous": {
                "name": "Spring",
                "status": "PAUSED",
                "objective": "OUTCOME_TRAFFIC",
                "daily_budget": 50.0,
                "lifetime_budget": None,
                "stop_time": "2027-01-15T00:00:00+0000",
            },
            "current": {"stop_time": "2027-01-15T00:00:00+00:00"},
            "stored_schedule": {"start_time": "2026-12-01T00:00:00+0000", "stop_time": "2027-01-15T00:00:00+0000"},
        },
    ),
    (
        campaigns.update_campaign,
        {"campaign_id": "123", "spend_cap": 150},
        campaign_answers(NO_SPEND_CAP),
        [
            ("GET", "123", {"fields": CAMPAIGN_READ + ",spend_cap"}, None),
            CURRENCY_READ,
            ("POST", "123", None, {"spend_cap": 15000}),
        ],
        {
            "ok": True,
            "action": "update_campaign",
            "target": {"campaign_id": "123"},
            "previous": {
                "name": "Spring",
                "status": "PAUSED",
                "objective": "OUTCOME_TRAFFIC",
                "daily_budget": 50.0,
                "lifetime_budget": None,
                "spend_cap": None,
            },
            "current": {"spend_cap": 150},
            "previous_unavailable": {"spend_cap": "Meta returned no value for it; it may not have been set."},
            "money_units": "major units of the ad account currency (USD)",
        },
    ),
    (
        creatives.create_ad_creative,
        {"account_id": "123", "name": "New", "object_story_spec": STORY},
        CREATE_ANSWERS,
        [("POST", "act_123/adcreatives", None, {"name": "New", "object_story_spec": STORY})],
        {"ok": True, "action": "create_ad_creative", "target": {"account_id": "act_123"}, "created": {"id": "555"}},
    ),
    (
        creatives.delete_creative,
        {"creative_id": "123"},
        creative_answers(),
        [("DELETE", "123", None, None)],
        {"ok": True, "action": "delete_creative", "target": {"creative_id": "123"}, "result": {"success": True}},
    ),
    (
        creatives.setup_ab_test,
        {"owner_id": "123", "name": "Test", "confidence_level": 0.9},
        STUDY_ANSWERS,
        [("POST", "123/ad_studies", None, {"name": "Test", "type": "SPLIT_TEST_V2", "confidence_level": 0.9})],
        {"ok": True, "action": "setup_ab_test", "target": {"owner_id": "123"}, "created": {"id": "999"}},
    ),
    (
        creatives.update_ad_creative,
        {"ad_id": "123", "creative_id": "888"},
        AD_ANSWERS,
        [("GET", "123", {"fields": "id,creative"}, None), ("POST", "123", None, {"creative": {"creative_id": "888"}})],
        {
            "ok": True,
            "action": "update_ad_creative",
            "target": {"ad_id": "123"},
            "previous": {"creative_id": "777"},
            "current": {"creative_id": "888"},
        },
    ),
    (
        creatives.update_creative,
        {"creative_id": "123", "name": "New"},
        creative_answers(),
        [("GET", "123", {"fields": CREATIVE_READ}, None), ("POST", "123", None, {"name": "New"})],
        {
            "ok": True,
            "action": "update_creative",
            "target": {"creative_id": "123"},
            "previous": PREVIOUS_CREATIVE,
            "current": {"name": "New"},
        },
    ),
    (
        creatives.update_creative,
        {"creative_id": "123", "name": "New", "adlabels": [{"name": "autumn"}], "adlabels_operation": "add"},
        creative_answers(),
        [
            ("GET", "123", {"fields": CREATIVE_LABEL_READ}, None),
            ("POST", "123", None, {"name": "New"}),
            ("POST", "123/adlabels", None, {"adlabels": [{"name": "autumn"}]}),
        ],
        {
            "ok": True,
            "action": "update_creative",
            "target": {"creative_id": "123"},
            "previous": {**PREVIOUS_CREATIVE, "adlabels": CREATIVE_LABELS},
            "current": {"name": "New", "adlabels": [*CREATIVE_LABELS, {"name": "autumn"}]},
            "adlabels_operation": "add",
            "adlabels_read_complete": True,
        },
    ),
    (
        creatives.update_creative,
        {"creative_id": "123", "adlabels": [{"id": "13"}], "adlabels_operation": "add"},
        creative_answers(CREATIVE_LABELS_PAGED),
        [("GET", "123", {"fields": CREATIVE_LABEL_READ}, None), ("POST", "123/adlabels", None, {"adlabels": [{"id": "13"}]})],
        {
            "ok": True,
            "action": "update_creative",
            "target": {"creative_id": "123"},
            "previous": {**PREVIOUS_CREATIVE, "adlabels": CREATIVE_LABELS},
            "current": {"adlabels": None},
            "adlabels_operation": "add",
            "adlabels_read_complete": False,
            "adlabels_note": (
                # Worded differently from master on purpose: a rehearsal shows the same note.
                "Only the first 100 labels could be read, so previous.adlabels is partial; the add only adds "
                "labels, so the full resulting set is not known."
            ),
        },
    ),
    (
        creatives.upload_creative_asset,
        {"account_id": "123", "image_url": "https://example.com/hero.png", "name": "Hero"},
        IMAGE_ANSWERS,
        [("POST", "act_123/adimages", None, {"url": "https://example.com/hero.png", "name": "Hero"})],
        {
            "ok": True,
            "action": "upload_creative_asset",
            "target": {"account_id": "act_123"},
            "uploaded": IMAGE_ANSWERS["POST act_123/adimages"],
        },
    ),
    (
        creatives.upload_creative_asset,
        {"account_id": "123", "file_path": "hero.png"},
        IMAGE_ANSWERS,
        [("POST", "act_123/adimages", None, {})],
        {
            "ok": True,
            "action": "upload_creative_asset",
            "target": {"account_id": "act_123"},
            "uploaded": IMAGE_ANSWERS["POST act_123/adimages"],
        },
    ),
]


@pytest.mark.parametrize("dry_run", ["absent", False])
@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "requests", "response"),
    OFF_CASES,
    ids=[f"{case[0].__name__}-{index}" for index, case in enumerate(OFF_CASES)],
)
def test_off_means_off(monkeypatch, image, tool, arguments, answers, requests, response, dry_run) -> None:
    graph = CannedGraph(monkeypatch, answers)
    called = arguments if dry_run == "absent" else {**arguments, "dry_run": dry_run}
    assert run_tool(tool, called) == response
    assert [(call.method, call.endpoint, call.params, call.data) for call in graph.calls] == requests
    assert [(call.method, call.endpoint) for call in graph.http] == [(method, path) for method, path, *_ in requests]


def test_off_means_off_sends_the_file_as_its_name_and_bytes(monkeypatch, image) -> None:
    graph = CannedGraph(monkeypatch, IMAGE_ANSWERS)
    run_tool(creatives.upload_creative_asset, {"account_id": "123", "file_path": "hero.png", "dry_run": False})
    assert [call.files for call in graph.calls] == [{"filename": ("hero.png", IMAGE_BYTES)}]


# Test 6: an argument the tool refuses is refused the same way under dry_run, with nothing sent.

LOGIN_URL = "https://user:pa55word@example.com/spring"

ERROR_CASES = [
    (campaigns.delete_campaign, {"campaign_id": "123/ads"}, campaign_answers(), ValidationError),
    (campaigns.delete_campaign, {"campaign_id": "123"}, {"GET 123": Reply(404, {}), "DELETE 123": Reply(404, {})}, MetaAdsError),
    (campaigns.update_campaign, {"campaign_id": "123"}, campaign_answers(), ValidationError),
    (campaigns.update_campaign, {"campaign_id": "123", "daily_budget": 10, "lifetime_budget": 10}, campaign_answers(), ValidationError),
    (campaigns.update_campaign, {"campaign_id": "123", "params": {"daily_budget": 1000}}, campaign_answers(), ValidationError),
    (campaigns.update_campaign, {"campaign_id": "123", "daily_budget": -5}, campaign_answers(), ValidationError),
    (
        # Refused after the read: the new start is after the stored stop.
        campaigns.update_campaign,
        {"campaign_id": "123", "start_time": "2027-02-01T00:00:00+00:00"},
        campaign_answers(),
        ValidationError,
    ),
    (
        campaigns.update_campaign,
        {"campaign_id": "123", "daily_budget": 10},
        {"GET 123": {"id": "999", "account_id": "1"}},
        MetaApiError,
    ),
    (creatives.create_ad_creative, {"account_id": "123", "name": "New", "object_story_spec": {**STORY, "link_data": {"link": LOGIN_URL}}}, CREATE_ANSWERS, ValidationError),
    (creatives.create_ad_creative, {"account_id": "123", "name": "New", "params": {"url_tags": f"next={LOGIN_URL}"}}, CREATE_ANSWERS, ValidationError),
    (creatives.create_ad_creative, {"account_id": "123", "name": "New", "object_story_spec": {"instagram_actor_id": "1"}}, CREATE_ANSWERS, ValidationError),
    (creatives.create_ad_creative, {"account_id": "123", "name": "New", "params": {"access_token": "x"}}, CREATE_ANSWERS, ValidationError),
    (creatives.delete_creative, {"creative_id": "../123"}, creative_answers(), ValidationError),
    (creatives.setup_ab_test, {"owner_id": "123", "name": "Test", "params": {"name": "Other"}}, STUDY_ANSWERS, ValidationError),
    (creatives.setup_ab_test, {"owner_id": "123", "name": "Test", "params": {"method": "DELETE"}}, STUDY_ANSWERS, ValidationError),
    (creatives.setup_ab_test, {"owner_id": "123?x=1", "name": "Test"}, STUDY_ANSWERS, ValidationError),
    (creatives.update_ad_creative, {"ad_id": " ", "creative_id": "888"}, AD_ANSWERS, ValidationError),
    (creatives.update_ad_creative, {"ad_id": "123", "creative_id": "888"}, {"GET 123": Reply(404, {})}, MetaAdsError),
    (creatives.update_creative, {"creative_id": "123"}, creative_answers(), ValidationError),
    (creatives.update_creative, {"creative_id": "123", "adlabels_operation": "add"}, creative_answers(), ValidationError),
    (creatives.update_creative, {"creative_id": "123", "adlabels": [{"name": "x"}], "adlabels_operation": "swap"}, creative_answers(), ValidationError),
    (creatives.update_creative, {"creative_id": "123", "object_story_spec": {**STORY, "link_data": {"link": LOGIN_URL}}}, creative_answers(), ValidationError),
    (
        # Refused after the read: the label to remove is not on the creative.
        creatives.update_creative,
        {"creative_id": "123", "adlabels": [{"name": "winter"}], "adlabels_operation": "remove"},
        creative_answers(),
        ValidationError,
    ),
    (
        # Refused after the read: the stored labels could not all be read, so a removal could lose some.
        creatives.update_creative,
        {"creative_id": "123", "adlabels": [{"name": "sale"}], "adlabels_operation": "remove"},
        creative_answers(CREATIVE_LABELS_PAGED),
        ValidationError,
    ),
    (creatives.upload_creative_asset, {"account_id": "123"}, IMAGE_ANSWERS, ValidationError),
    (creatives.upload_creative_asset, {"account_id": "123", "file_path": "hero.png", "image_url": "https://example.com/x.png"}, IMAGE_ANSWERS, ValidationError),
    (creatives.upload_creative_asset, {"account_id": "123", "image_url": "https://user:pa55word@example.com/x.png"}, IMAGE_ANSWERS, ValidationError),
    (creatives.upload_creative_asset, {"account_id": "123", "file_path": "missing.png"}, IMAGE_ANSWERS, ValidationError),
    (creatives.upload_creative_asset, {"account_id": "123", "file_path": "hero.gif"}, IMAGE_ANSWERS, ValidationError),
]


@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "error"),
    ERROR_CASES,
    ids=[f"{case[0].__name__}-{index}" for index, case in enumerate(ERROR_CASES)],
)
def test_a_refused_argument_is_refused_the_same_way_under_dry_run(monkeypatch, image, tool, arguments, answers, error) -> None:
    (image.parent / "hero.gif").write_bytes(b"GIF89a")
    real_graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(error) as real:
        run_tool(tool, arguments)
    # The real call is refused before any change leaves (a delete of a missing object is refused by Meta).
    assert [call for call in real_graph.http if call.method != "GET"] == [] or tool in DELETE_TOOLS
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(error) as rehearsed:
        run_tool(tool, {**arguments, "dry_run": True})
    assert type(rehearsed.value) is type(real.value)
    assert str(rehearsed.value) == str(real.value)
    graph.assert_nothing_left()
    # A login in a URL is never repeated back.
    assert "pa55word" not in str(rehearsed.value)


@pytest.mark.parametrize(
    ("tool", "arguments", "answers"),
    [
        (
            creatives.create_ad_creative,
            {"account_id": "123", "name": "New", "object_story_spec": {**STORY, "link_data": {"link": LOGIN_URL}}},
            CREATE_ANSWERS,
        ),
        (creatives.update_creative, {"creative_id": "123", "params": {"url_tags": f"next={LOGIN_URL}"}}, creative_answers()),
        (creatives.upload_creative_asset, {"account_id": "123", "image_url": LOGIN_URL}, IMAGE_ANSWERS),
    ],
    ids=["create_ad_creative", "update_creative", "upload_creative_asset"],
)
def test_a_url_login_is_refused_before_anything_is_sent_or_read_under_dry_run(monkeypatch, tool, arguments, answers) -> None:
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(ValidationError):
        run_tool(tool, {**arguments, "dry_run": True})
    assert graph.calls == [] and graph.http == []


# Test 8: no secret in a rehearsal. An app secret is configured so every read carries appsecret_proof.


@pytest.mark.parametrize(("tool", "arguments", "answers", "show", "changes"), CASES, ids=CASE_IDS)
def test_no_token_proof_code_path_or_file_contents_in_any_rehearsal(
    monkeypatch, image, tool, arguments, answers, show, changes
) -> None:
    monkeypatch.setenv("META_APP_SECRET", "test-app-secret")
    reload_settings()
    graph = CannedGraph(monkeypatch, answers)
    rehearsal = run_tool(tool, {**arguments, "dry_run": True})
    assert rehearsal["dry_run"] is True and rehearsal["sent"] is False
    proofs = [call.params["appsecret_proof"] for call in graph.http if call.params]
    assert_no_secrets(rehearsal, "test-app-secret", *proofs, CODE, str(image), str(image.parent))
    text = json.dumps(rehearsal)
    assert IMAGE_BYTES.decode("latin-1") not in text
    assert repr(IMAGE_BYTES) not in text


def test_reads_under_a_rehearsal_carry_the_proof_so_the_secret_check_is_live(monkeypatch) -> None:
    monkeypatch.setenv("META_APP_SECRET", "test-app-secret")
    reload_settings()
    graph = CannedGraph(monkeypatch, creative_answers())
    run_tool(creatives.update_creative, {"creative_id": "123", "name": "New", "dry_run": True})
    assert [bool(call.params.get("appsecret_proof")) for call in graph.http] == [True]


# The secrets decorator (keeps_call_secrets) still works on a real call and on a rehearsal.


def test_create_ad_creative_hides_a_partnership_code_in_a_real_call_and_a_rehearsal(monkeypatch) -> None:
    arguments = {
        "account_id": "123",
        "name": "Partnership",
        "object_story_spec": STORY,
        "params": {"branded_content": {"instagram_boost_post_access_token": CODE}},
    }
    # Meta repeats the code in its answer: the real response hides it, as before.
    answers = {"POST act_123/adcreatives": {"id": "555", "echo": CODE}}
    real_graph = CannedGraph(monkeypatch, answers)
    real = run_tool(creatives.create_ad_creative, arguments)
    assert real_graph.change_calls()[0].data["branded_content"] == {"instagram_boost_post_access_token": CODE}
    assert real["created"] == {"id": "555", "echo": CODE_SHOWN}
    CannedGraph(monkeypatch, answers)
    rehearsal = run_tool(creatives.create_ad_creative, {**arguments, "dry_run": True})
    assert rehearsal["would_send"]["data"]["branded_content"] == {"instagram_boost_post_access_token": CODE_SHOWN}
    assert CODE not in json.dumps(rehearsal)


@pytest.mark.parametrize("dry_run", [False, True])
def test_update_creative_hides_a_partnership_code_in_an_error_in_a_real_call_and_a_rehearsal(monkeypatch, dry_run) -> None:
    arguments = {"creative_id": "123", "object_story_spec": {**STORY, "branded_content": {"facebook_boost_post_access_token": CODE}}}
    answers = {"GET 123": Reply(400, {"error": {"message": f"Invalid code {CODE}", "code": 100}})}
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(MetaAdsError) as raised:
        run_tool(creatives.update_creative, {**arguments, "dry_run": dry_run})
    assert CODE not in str(raised.value)
    assert CODE not in json.dumps(raised.value.to_public_dict(), default=str)
    assert graph.change_calls() == []


def test_update_creative_rehearsal_hides_a_code_the_real_response_shows_in_current(monkeypatch) -> None:
    """current is the caller's change as given (kept on purpose); would_send is not a kept place."""
    arguments = {"creative_id": "123", "object_story_spec": {**STORY, "branded_content": {"facebook_boost_post_access_token": CODE}}}
    CannedGraph(monkeypatch, creative_answers())
    real = run_tool(creatives.update_creative, arguments)
    assert real["current"]["object_story_spec"]["branded_content"] == {"facebook_boost_post_access_token": CODE}
    CannedGraph(monkeypatch, creative_answers())
    rehearsal = run_tool(creatives.update_creative, {**arguments, "dry_run": True})
    assert rehearsal["would_send"]["data"]["object_story_spec"]["branded_content"] == {
        "facebook_boost_post_access_token": CODE_SHOWN
    }


def test_upload_creative_asset_hides_the_path_in_a_real_call_and_shows_only_the_sent_name_in_a_rehearsal(
    monkeypatch, image
) -> None:
    # Meta repeats the full path in its answer: the real response hides it and keeps the image key, as before.
    answers = {"POST act_123/adimages": {"images": {"hero.png": {"hash": "abc", "note": f"from {image}"}}}}
    CannedGraph(monkeypatch, answers)
    real = run_tool(creatives.upload_creative_asset, {"account_id": "123", "file_path": str(image)})
    assert real["uploaded"] == {"images": {"hero.png": {"hash": "abc", "note": f"from {creatives.FILE_SHOWN}"}}}
    graph = CannedGraph(monkeypatch, answers)
    rehearsal = run_tool(creatives.upload_creative_asset, {"account_id": "123", "file_path": str(image), "dry_run": True})
    assert rehearsal["would_send"]["files"] == {"filename": {"file_name": "hero.png", "size_bytes": len(IMAGE_BYTES)}}
    assert str(image) not in json.dumps(rehearsal)
    graph.assert_nothing_left()


def test_upload_creative_asset_hides_the_file_name_everywhere_else_in_a_rehearsal(monkeypatch, image) -> None:
    """Only would_send's file name is shown as sent; the same name elsewhere (here, the image's name) is hidden."""
    CannedGraph(monkeypatch, IMAGE_ANSWERS)
    rehearsal = run_tool(
        creatives.upload_creative_asset, {"account_id": "123", "file_path": "hero.png", "name": "hero.png", "dry_run": True}
    )
    assert rehearsal["would_send"]["files"]["filename"]["file_name"] == "hero.png"
    assert rehearsal["would_send"]["data"] == {"name": creatives.FILE_SHOWN}


def test_upload_creative_asset_makes_no_fetch_of_its_own_for_a_link(monkeypatch) -> None:
    """The link is passed to Meta in the request; the tool itself fetches nothing."""
    graph = CannedGraph(monkeypatch, IMAGE_ANSWERS)
    run_tool(creatives.upload_creative_asset, {"account_id": "123", "image_url": "https://example.com/hero.png", "dry_run": True})
    assert graph.http == []
    assert [(call.method, call.endpoint) for call in graph.calls] == [("POST", "act_123/adimages")]


def test_secret_decorators_stay_above_rehearsable() -> None:
    for name in ("create_ad_creative", "update_creative", "upload_creative_asset"):
        function = REGISTERED[name].fn
        assert hasattr(function, "__secret_arguments__"), name
        assert function.__rehearsable__ is True
        # The function under the secrets decorator is the rehearsable one.
        assert getattr(function.__wrapped__, "__rehearsable__", False) is True
        assert not hasattr(function.__wrapped__, "__secret_arguments__")


# Documents: the sentence each description gains.


@pytest.mark.parametrize(
    ("name", "sentence"),
    [
        ("delete_campaign", "dry_run reads the object and deletes nothing."),
        ("delete_creative", "dry_run reads the object and deletes nothing."),
        *[
            (name, "dry_run returns what would be sent and sends nothing.")
            for name in (
                "update_campaign",
                "create_ad_creative",
                "setup_ab_test",
                "update_ad_creative",
                "update_creative",
                "upload_creative_asset",
            )
        ],
    ],
)
def test_description_states_what_dry_run_does(name, sentence) -> None:
    assert REGISTERED[name].description.endswith(" " + sentence)


# The input schema: dry_run is an optional boolean, default false, last; the other parameters
# are those each tool had at commit 63bdc94 (names in order, required, defaults).

SCHEMA_BEFORE = {
    "delete_campaign": (["campaign_id"], ["campaign_id"], {}),
    "update_campaign": (
        ["campaign_id", "name", "status", "objective", "daily_budget", "lifetime_budget", "params", "spend_cap",
         "start_time", "stop_time", "adlabels"],
        ["campaign_id"],
        {key: None for key in ("name", "status", "objective", "daily_budget", "lifetime_budget", "params", "spend_cap",
                               "start_time", "stop_time", "adlabels")},
    ),
    "create_ad_creative": (
        ["account_id", "name", "object_story_spec", "asset_feed_spec", "title", "body", "image_hash",
         "degrees_of_freedom_spec", "params"],
        ["account_id", "name"],
        {key: None for key in ("object_story_spec", "asset_feed_spec", "title", "body", "image_hash",
                               "degrees_of_freedom_spec", "params")},
    ),
    "delete_creative": (["creative_id"], ["creative_id"], {}),
    "setup_ab_test": (
        ["owner_id", "name", "description", "ad_study_type", "cell_ids", "start_time", "end_time", "observation_type",
         "confidence_level", "hypothesis", "params"],
        ["owner_id", "name"],
        {"ad_study_type": "SPLIT_TEST_V2", **{key: None for key in ("description", "cell_ids", "start_time", "end_time",
                                                                     "observation_type", "confidence_level",
                                                                     "hypothesis", "params")}},
    ),
    "update_ad_creative": (["ad_id", "creative_id"], ["ad_id", "creative_id"], {}),
    "update_creative": (
        ["creative_id", "name", "title", "body", "status", "object_story_spec", "asset_feed_spec", "params", "adlabels",
         "adlabels_operation"],
        ["creative_id"],
        {key: None for key in ("name", "title", "body", "status", "object_story_spec", "asset_feed_spec", "params",
                               "adlabels", "adlabels_operation")},
    ),
    "upload_creative_asset": (
        ["account_id", "file_path", "image_url", "name"],
        ["account_id"],
        {"file_path": None, "image_url": None, "name": None},
    ),
}


@pytest.mark.parametrize("name", sorted(SCHEMA_BEFORE))
def test_schema_shows_dry_run_as_optional_boolean_last_and_other_parameters_unchanged(name) -> None:
    tool = REGISTERED[name]
    properties = tool.parameters["properties"]
    assert properties["dry_run"] == {"default": False, "type": "boolean"}
    assert "dry_run" not in tool.parameters.get("required", [])
    names, required, defaults = SCHEMA_BEFORE[name]
    assert list(properties) == [*names, "dry_run"]
    assert sorted(tool.parameters.get("required", [])) == sorted(required)
    shown_defaults = {key: value["default"] for key, value in properties.items() if "default" in value and key != "dry_run"}
    assert shown_defaults == defaults
    # The decorators are transparent to the framework: the schema read from the registered
    # function is the one read from the undecorated function.
    function = tool.fn
    assert Tool.from_function(function).parameters == Tool.from_function(inspect.unwrap(function)).parameters
    assert function.__rehearsable__ is True
    assert function is getattr(campaigns if name.endswith("campaign") else creatives, name)


def test_case_table_covers_every_tool() -> None:
    tools = {case[0].__name__ for case in CASES}
    assert tools == set(SCHEMA_BEFORE)
    assert {case[0].__name__ for case in OFF_CASES} == set(SCHEMA_BEFORE)
    assert {case[0].__name__ for case in ERROR_CASES} == set(SCHEMA_BEFORE)
