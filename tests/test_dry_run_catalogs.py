"""dry_run on the eight catalog tools in catalogs.py and the seven in catalog_feeds.py.

Design tests 2 (nothing leaves), 3 (the rehearsal is truthful), 4 (off means off),
6 (errors) and 8 (secrets), what each rehearsal attaches, the description sentence, and
the input schema. None of the fifteen sends more than one change request, so none states
later_requests.

Every tool here sits under a secrets decorator (catalogs._masked or
catalog_feeds._secrets_masked) placed above rehearsable, so a rehearsal's response and an
error raised during a rehearsal are masked the way a real call's are; the tests in the
"Secrets" section check that for both.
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
    import json
    import re

    import pytest

    from meta_ads_mcp.config import reload_settings
    from meta_ads_mcp.coordinator import mcp_server
    from meta_ads_mcp.errors import MetaApiError, NotFoundError, ValidationError
    from meta_ads_mcp.tools import catalog_feeds, catalogs

pytestmark = pytest.mark.usefixtures("no_http")

REGISTERED = {tool.name: tool for tool in mcp_server.local_provider._components.values() if hasattr(tool, "fn")}

# Meta's answer when a read asks for a field it will not read (error code 100).
REFUSED_FIELD = Reply(400, {"error": {"message": "(#100) Tried accessing nonexisting field", "type": "OAuthException", "code": 100}})


def _top_level(fields: str) -> list[str]:
    """The field names a read asked for, with nested selections such as latest_upload{...} cut to their name."""
    return re.sub(r"\{[^}]*\}", "", fields).split(",")


def _projected(stored: dict, refuse: frozenset[str] = frozenset()):
    """A canned read of an object that returns only the fields asked for, or refuses a read naming one of refuse."""

    def answer(call):
        asked = _top_level((call.params or {}).get("fields", ""))
        if refuse.intersection(asked):
            return REFUSED_FIELD
        return {key: value for key, value in stored.items() if key in asked or key == "id"}

    return answer


def _shown_catalog(request: dict) -> dict:
    """A recorded request as catalogs._masked shows it: credential keys and URL passwords masked."""
    return catalogs._shown(request)


def _shown_feed(request: dict) -> dict:
    """A recorded request as catalog_feeds._secrets_masked shows it: password keys and URL passwords masked."""
    return catalog_feeds._redact(request)


# ---------------------------------------------------------------- stored objects

CATALOG = {
    "id": "123",
    "name": "Shop",
    "vertical": "commerce",
    "default_image_url": "https://img.example/default.jpg",
    "checkout_urls": [{"country": "US", "url": "https://shop.example/checkout"}],
    "store_catalog_settings": {"page": "9"},
}
PRODUCT = {
    "id": "123",
    "retailer_id": "SKU-1",
    "name": "Mug",
    "availability": "in stock",
    "price": "$10.00",
    "currency": "USD",
    "url": "https://shop.example/mug",
    "image_url": "https://img.example/mug.jpg",
    "brand": "Acme",
    "visibility": "staging",
    "description": "A mug",
    "custom_number_0": 4,
}
PRODUCT_SET = {"id": "123", "name": "Mugs", "filter": {"brand": {"eq": "Acme"}}, "product_count": 12, "retailer_id": "SET-1"}
PRICE_FILTER = {"and": [{"sale_price_amount": {"lt": 5000}}, {"currency": {"eq": "USD"}}]}  # under 50.00
FEED = {
    "id": "123",
    "name": "Main",
    "file_name": "old.csv",
    "default_currency": "USD",
    "deletion_enabled": False,
    "schedule": {"interval": "DAILY", "url": "https://feeds.example/old.csv"},
    "product_count": 30,
}
RULE = {"id": "123", "attribute": "brand", "rule_type": "mapping_rule", "params": {"map_from": "maker"}}


def _sources(*rows: dict) -> dict:
    return {"data": list(rows), "paging": {}}


PIXEL = {"id": "77", "name": "Pixel", "source_type": "PIXEL"}
APP = {"id": "78", "name": "App", "source_type": "APP"}

CATALOG_ANSWERS = {"GET 123": _projected(CATALOG), "POST 123": {"success": True}}
PRODUCT_ANSWERS = {"GET 123": _projected(PRODUCT), "POST 123": {"success": True}, "DELETE 123": {"success": True}}
PRODUCT_SET_ANSWERS = {"GET 123": _projected(PRODUCT_SET), "POST 123": {"success": True}, "DELETE 123": {"success": True}}
FEED_ANSWERS = {"GET 123": _projected(FEED), "POST 123": {"success": True}, "DELETE 123": {"success": True}}
RULE_ANSWERS = {"GET 123": _projected(RULE), "DELETE 123": {"success": True}}
CREATE_ANSWERS = {
    "POST 1/owned_product_catalogs": {"id": "555"},
    "POST 123/products": {"id": "556"},
    "POST 123/product_sets": {"id": "557"},
    "POST 123/product_feeds": {"id": "558"},
    "POST 123/rules": {"id": "559"},
}


def _event_sources(*rows: dict) -> dict:
    return {
        "GET 123/external_event_sources": _sources(*rows),
        "POST 123/external_event_sources": {"success": True},
        "DELETE 123/external_event_sources": {"success": True},
    }


PARTNER_TOKEN = "partner-token-5521"
FEED_PASSWORD = "feed-password-8813"
URL_PASSWORD = "url-password-4417"
SCHEDULE = {"url": "https://feeds.example/feed.csv", "interval": "daily", "hour": 22}
SCHEDULE_WITH_LOGIN = {**SCHEDULE, "username": "feeduser", "password": FEED_PASSWORD}

# Every argument combination that changes which requests are sent: (tool, arguments, answers, show).
# show is how the secrets decorator above rehearsable masks the request, for cases whose
# request holds something it masks; None where it masks nothing.
CASES = [
    # create_catalog: one POST; params is merged into it.
    (catalogs.create_catalog, {"business_id": "1", "name": "Shop"}, CREATE_ANSWERS, None),
    (
        catalogs.create_catalog,
        {"business_id": "1", "name": "Shop", "vertical": "hotels",
         "params": {"partner_integration": {"external_access_token": PARTNER_TOKEN, "partner": "x"}}},
        CREATE_ANSWERS,
        _shown_catalog,
    ),
    (
        catalogs.create_catalog,
        {"business_id": "1", "name": "Shop",
         "params": {"partner_integration": json.dumps({"external_access_token": PARTNER_TOKEN})}},
        CREATE_ANSWERS,
        _shown_catalog,
    ),
    # update_catalog: a read of the fixed fields (plus a field a change touches), then one POST.
    (catalogs.update_catalog, {"catalog_id": "123", "name": "New shop"}, CATALOG_ANSWERS, None),
    (
        catalogs.update_catalog,
        {"catalog_id": "123", "params": {"checkout_url": "https://shop.example/pay", "checkout_country": "US"}},
        CATALOG_ANSWERS,
        None,
    ),
    (
        # Meta refuses the extra field: the read is repeated without it.
        catalogs.update_catalog,
        {"catalog_id": "123", "params": {"store_catalog_settings": {"page": "10"}}},
        {**CATALOG_ANSWERS, "GET 123": _projected(CATALOG, frozenset({"store_catalog_settings"}))},
        None,
    ),
    (
        catalogs.update_catalog,
        {"catalog_id": "123", "name": "New",
         "params": {"partner_integration": {"external_access_token": PARTNER_TOKEN}, "flag": True}},
        CATALOG_ANSWERS,
        _shown_catalog,
    ),
    # create_catalog_product: one POST.
    (
        catalogs.create_catalog_product,
        {"catalog_id": "123", "retailer_id": "SKU-1", "name": "Mug", "price": 10, "currency": "usd",
         "url": "https://shop.example/mug", "image_url": "https://img.example/mug.jpg"},
        CREATE_ANSWERS,
        None,
    ),
    (
        catalogs.create_catalog_product,
        {"catalog_id": "123", "retailer_id": "SKU-2", "name": "Cup", "price": 12.5, "currency": "EUR",
         "url": "https://shop.example/cup", "image_url": "https://img.example/cup.jpg", "availability": "preorder",
         "description": "A cup", "brand": "Acme", "condition": "new", "sale_price": 9.99, "visibility": "published",
         "allow_upsert": True, "params": {"custom_data": {"password": "not-a-credential"}, "color": "red"}},
        CREATE_ANSWERS,
        None,
    ),
    # update_catalog_product: a read of the detail fields (plus fields a change touches), then one POST.
    (catalogs.update_catalog_product, {"product_id": "123", "price": 12.5}, PRODUCT_ANSWERS, None),
    (catalogs.update_catalog_product, {"product_id": "123", "params": {"live_special_price": 599}}, PRODUCT_ANSWERS, None),
    (
        catalogs.update_catalog_product,
        {"product_id": "123", "name": "Big mug", "params": {"custom_number_0": 5}},
        PRODUCT_ANSWERS,
        None,
    ),
    (
        catalogs.update_catalog_product,
        {"product_id": "123", "params": {"custom_number_0": 5}},
        {**PRODUCT_ANSWERS, "GET 123": _projected(PRODUCT, frozenset({"custom_number_0"}))},
        None,
    ),
    (
        catalogs.update_catalog_product,
        {"product_id": "123", "availability": "out of stock", "params": {"write_only_option": "x"}},
        PRODUCT_ANSWERS,
        None,
    ),
    # delete_catalog_product: the read it already makes, then one DELETE.
    (catalogs.delete_catalog_product, {"product_id": "123"}, PRODUCT_ANSWERS, None),
    # create_product_set: one POST.
    (catalogs.create_product_set, {"catalog_id": "123", "name": "Mugs", "filter": {"brand": {"eq": "Acme"}}}, CREATE_ANSWERS, None),
    (catalogs.create_product_set, {"catalog_id": "123", "name": "All", "filter": "", "retailer_id": "SET-2"}, CREATE_ANSWERS, None),
    (
        catalogs.create_product_set,
        {"catalog_id": "123", "name": "Red", "filter": '{"color": {"eq": "red"}}', "params": {"metadata": "x"}},
        CREATE_ANSWERS,
        None,
    ),
    (catalogs.create_product_set, {"catalog_id": "123", "name": "Under 50", "filter": PRICE_FILTER}, CREATE_ANSWERS, None),
    # update_product_set: a read, then one POST.
    (catalogs.update_product_set, {"product_set_id": "123", "name": "Big mugs"}, PRODUCT_SET_ANSWERS, None),
    (
        catalogs.update_product_set,
        {"product_set_id": "123", "filter": '{"brand": {"eq": "Other"}}', "retailer_id": "SET-9"},
        PRODUCT_SET_ANSWERS,
        None,
    ),
    # A price only in the stored filter (a hotel's, in Meta's JSON text), and one only in the new filter (a flight's).
    (
        catalogs.update_product_set, {"product_set_id": "123", "filter": {"brand": {"eq": "Other"}}},
        {**PRODUCT_SET_ANSWERS, "GET 123": {"id": "123", "filter": '{"base_price_amount":{"lt":4999}}', "product_count": 8}},
        None,
    ),
    (catalogs.update_product_set, {"product_set_id": "123", "filter": {"price": {"lt": 30000}}}, PRODUCT_SET_ANSWERS, None),
    # delete_product_set: the read it already makes, then one DELETE.
    (catalogs.delete_product_set, {"product_set_id": "123"}, PRODUCT_SET_ANSWERS, None),
    (
        catalogs.delete_product_set, {"product_set_id": "123"},
        {**PRODUCT_SET_ANSWERS, "GET 123": {"id": "123", "name": "Offers", "filter": PRICE_FILTER}}, None,
    ),
    # create_product_feed: one POST.
    (catalog_feeds.create_product_feed, {"catalog_id": "123", "name": "Main"}, CREATE_ANSWERS, None),
    (
        catalog_feeds.create_product_feed,
        {"catalog_id": "123", "name": "Main", "schedule": SCHEDULE_WITH_LOGIN,
         "update_schedule": {**SCHEDULE, "interval": "hourly", "password": FEED_PASSWORD},
         "file_name": "f.csv", "country": "us", "default_currency": "usd", "feed_type": "products",
         "delimiter": ",", "encoding": "UTF-8", "quoted_fields_mode": "on", "deletion_enabled": True},
        CREATE_ANSWERS,
        _shown_feed,
    ),
    (
        catalog_feeds.create_product_feed,
        {"catalog_id": "123", "name": "French", "ingestion_source_type": "supplementary_feed",
         "primary_feed_ids": ["44"], "override_type": "language", "override_value": "fr_XX"},
        CREATE_ANSWERS,
        None,
    ),
    (
        # A password given in params is masked like one in a schedule.
        catalog_feeds.create_product_feed,
        {"catalog_id": "123", "name": "Main", "params": {"password": FEED_PASSWORD, "rules": "x"}},
        CREATE_ANSWERS,
        _shown_feed,
    ),
    # update_product_feed: a read, then one POST.
    (catalog_feeds.update_product_feed, {"feed_id": "123", "name": "Renamed"}, FEED_ANSWERS, None),
    (catalog_feeds.update_product_feed, {"feed_id": "123", "schedule": SCHEDULE_WITH_LOGIN}, FEED_ANSWERS, _shown_feed),
    (
        catalog_feeds.update_product_feed,
        {"feed_id": "123", "params": {"file_name": "new.csv"}, "deletion_enabled": True, "encoding": "latin1"},
        FEED_ANSWERS,
        None,
    ),
    (catalog_feeds.update_product_feed, {"feed_id": "123", "params": {"write_only_option": True}}, FEED_ANSWERS, None),
    # delete_product_feed: the read it already makes, then one DELETE.
    (catalog_feeds.delete_product_feed, {"feed_id": "123"}, FEED_ANSWERS, None),
    # create_feed_rule: one POST; params is a data map.
    (catalog_feeds.create_feed_rule, {"feed_id": "123", "attribute": "brand", "rule_type": "mapping_rule",
                                      "params": {"map_from": "maker"}}, CREATE_ANSWERS, None),
    (catalog_feeds.create_feed_rule, {"feed_id": "123", "attribute": "color", "rule_type": "Value_Mapping_Rule",
                                      "params": {"password": "Kennwort", "rot": "red"}}, CREATE_ANSWERS, None),
    (
        catalog_feeds.create_feed_rule,
        {"feed_id": "123", "attribute": "image_link", "rule_type": "fallback_rule",
         "params": {"user_default_value": f"https://user:{URL_PASSWORD}@img.example/a.jpg"}},
        CREATE_ANSWERS,
        _shown_feed,
    ),
    # delete_feed_rule: the read it already makes, then one DELETE.
    (catalog_feeds.delete_feed_rule, {"rule_id": "123"}, RULE_ANSWERS, None),
    # connect_catalog_event_source: a read of the connected sources, then one POST unless already connected.
    (catalog_feeds.connect_catalog_event_source, {"catalog_id": "123", "event_source_id": "78"}, _event_sources(PIXEL), None),
    (
        # A connected source without an id leaves the list incomplete; the POST is sent either way.
        catalog_feeds.connect_catalog_event_source,
        {"catalog_id": "123", "event_source_id": "78"},
        _event_sources(PIXEL, {"name": "No id"}),
        None,
    ),
    # disconnect_catalog_event_source: a read of the connected sources, then one DELETE.
    (catalog_feeds.disconnect_catalog_event_source, {"catalog_id": "123", "event_source_id": "77"}, _event_sources(PIXEL, APP), None),
    (
        # Not among the sources read, but the list is incomplete: the DELETE is sent.
        catalog_feeds.disconnect_catalog_event_source,
        {"catalog_id": "123", "event_source_id": "79"},
        _event_sources(PIXEL, {"name": "No id"}),
        None,
    ),
]
CASE_IDS = [f"{tool.__name__}-{index}" for index, (tool, *_rest) in enumerate(CASES)]

CATALOG_TOOLS = [
    "create_catalog", "create_catalog_product", "create_product_set", "delete_catalog_product",
    "delete_product_set", "update_catalog", "update_catalog_product", "update_product_set",
]
FEED_TOOLS = [
    "connect_catalog_event_source", "create_feed_rule", "create_product_feed", "delete_feed_rule",
    "delete_product_feed", "disconnect_catalog_event_source", "update_product_feed",
]
DELETE_TOOLS = {"delete_catalog_product", "delete_product_set", "delete_product_feed", "delete_feed_rule"}


def test_every_tool_has_a_case() -> None:
    assert {tool.__name__ for tool, *_ in CASES} == set(CATALOG_TOOLS) | set(FEED_TOOLS)


@pytest.fixture(autouse=True)
def writable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("META_READ_ONLY", raising=False)
    reload_settings()


# ---------------------------------------------------------------- tests 2 and 3


@pytest.mark.parametrize(("tool", "arguments", "answers", "show"), CASES, ids=CASE_IDS)
def test_rehearsal_sends_nothing_and_is_truthful(monkeypatch, tool, arguments, answers, show) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers, show=show)
    assert len(check.real.change_calls()) == 1, "each of these tools sends exactly one change request"
    assert "later_requests" not in check.rehearsal
    assert "requests" not in check.rehearsal
    # The rehearsal makes exactly the reads the real call makes before its change; no new read.
    real_reads = [(call.endpoint, call.params) for call in check.real.calls if not call.is_change]
    rehearsal_reads = [(call.endpoint, call.params) for call in check.rehearsed.calls if not call.is_change]
    assert rehearsal_reads == real_reads
    assert check.rehearsed.calls[-1].is_change


# ---------------------------------------------------------------- what each rehearsal attaches


def _attached(rehearsal: dict) -> dict:
    """The keys a tool attached, beyond those the rehearsal response always has."""
    return {key: value for key, value in rehearsal.items()
            if key not in {"ok", "action", "dry_run", "sent", "would_send", "message"}}


@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "show"),
    [case for case in CASES if case[0].__name__.startswith("create_")],
    ids=[case_id for case_id, case in zip(CASE_IDS, CASES) if case[0].__name__.startswith("create_")],
)
def test_create_rehearsal_attaches_only_the_unit_of_a_price(monkeypatch, tool, arguments, answers, show) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers, show=show)
    assert _attached(check.rehearsal) == _units_of_a_price(arguments)


def _units_of_a_price(shown: dict) -> dict:
    """The note for a price in a product's fields or in a product set filter; nothing where no price is shown."""
    text = json.dumps(shown)
    if "price" not in text:
        return {}
    return {"money_units": catalogs._FILTER_PRICE_UNITS if '"filter"' in text else catalogs._PRICE_UNITS}


UPDATE_CASES = [case for case in CASES if case[0].__name__.startswith("update_")]
UPDATE_IDS = [case_id for case_id, case in zip(CASE_IDS, CASES) if case[0].__name__.startswith("update_")]


@pytest.mark.parametrize(("tool", "arguments", "answers", "show"), UPDATE_CASES, ids=UPDATE_IDS)
def test_update_rehearsal_attaches_previous_in_the_form_the_real_response_uses(
    monkeypatch, tool, arguments, answers, show
) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers, show=show)
    expected = {"previous": check.real_result["previous"]}
    if "previous_unavailable" in check.real_result:
        expected["previous_unavailable"] = check.real_result["previous_unavailable"]
    expected.update(_units_of_a_price({**expected, **arguments}))
    assert _attached(check.rehearsal) == expected


def test_update_catalog_rehearsal_previous_names_a_refused_field(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalogs.update_catalog,
        {"catalog_id": "123", "params": {"store_catalog_settings": {"page": "10"}}},
        {**CATALOG_ANSWERS, "GET 123": _projected(CATALOG, frozenset({"store_catalog_settings"}))},
    )
    assert check.rehearsal["previous"] == {
        "name": "Shop", "vertical": "commerce", "da_display_settings": None,
        "default_image_url": "https://img.example/default.jpg", "fallback_image_url": None,
    }
    assert check.rehearsal["previous_unavailable"] == {
        "store_catalog_settings": catalogs._REFUSED_PREVIOUS.format(field="store_catalog_settings"),
    }
    assert check.rehearsal["would_send"] == {"method": "POST", "path": "123", "data": {"store_catalog_settings": {"page": "10"}}}
    assert [call.params["fields"].endswith("store_catalog_settings") for call in check.rehearsed.calls[:2]] == [True, False]


def test_update_catalog_product_rehearsal_previous(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalogs.update_catalog_product,
        {"product_id": "123", "name": "Big mug", "price": 12.5, "params": {"custom_number_0": 5, "write_only": "x"}},
        PRODUCT_ANSWERS,
    )
    assert check.rehearsal["previous"] == {"name": "Mug", "price": "$10.00", "custom_number_0": 4}
    assert check.rehearsal["previous_unavailable"] == {"write_only": catalogs._UNREADABLE_PREVIOUS}
    assert check.rehearsal["would_send"]["data"] == {"name": "Big mug", "price": 1250, "custom_number_0": 5, "write_only": "x"}


def test_update_product_set_rehearsal_previous(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalogs.update_product_set, {"product_set_id": "123", "name": "Big mugs"}, PRODUCT_SET_ANSWERS,
    )
    assert _attached(check.rehearsal) == {"previous": {"name": "Mugs", "product_count": 12}}


def test_update_product_feed_rehearsal_previous(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalog_feeds.update_product_feed,
        {"feed_id": "123", "name": "Renamed", "schedule": SCHEDULE_WITH_LOGIN, "params": {"write_only_option": True}},
        FEED_ANSWERS, show=_shown_feed,
    )
    assert _attached(check.rehearsal) == {
        "previous": {"name": "Main", "schedule": {"interval": "DAILY", "url": "https://feeds.example/old.csv"}},
        "previous_unavailable": {
            "write_only_option": "not a field this server reads back from a product feed",
            "schedule.password": "schedule passwords are never shown in responses",
        },
    }


@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "fields", "stored"),
    [
        (catalogs.delete_catalog_product, {"product_id": "123"}, PRODUCT_ANSWERS, catalogs.PRODUCT_DETAIL_FIELDS, PRODUCT),
        (catalogs.delete_product_set, {"product_set_id": "123"}, PRODUCT_SET_ANSWERS, catalogs.PRODUCT_SET_FIELDS, PRODUCT_SET),
        (catalog_feeds.delete_product_feed, {"feed_id": "123"}, FEED_ANSWERS, catalog_feeds.FEED_FIELDS, FEED),
        (catalog_feeds.delete_feed_rule, {"rule_id": "123"}, RULE_ANSWERS, catalog_feeds.RULE_FIELDS, RULE),
    ],
    ids=lambda value: value.__name__ if callable(value) and hasattr(value, "__name__") else None,
)
def test_delete_rehearsal_attaches_the_read_the_tool_already_makes(monkeypatch, tool, arguments, answers, fields, stored) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers)
    # Only the feed-rule delete adds a warning: Meta's live API has answered that it is retired.
    warning = check.rehearsal.pop("warning", None)
    assert warning == (catalog_feeds.RULE_DELETE_MAY_BE_REFUSED if tool is catalog_feeds.delete_feed_rule else None)
    assert check.rehearsal == {
        "ok": True,
        "action": tool.__name__,
        "dry_run": True,
        "sent": False,
        "would_send": {"method": "DELETE", "path": "123", "data": {}},
        # Everything stored that the read asked for (the product's custom_number_0 is not asked for).
        "previous": {key: value for key, value in stored.items() if key in _top_level(",".join(fields))},
        "message": f"Nothing was changed at Meta. would_send is the first change request {tool.__name__} would send for these arguments.",
    }
    assert check.rehearsal["previous"] == check.real_result["previous"]
    # One read, the same in the real call and the rehearsal, with the fields the real delete reads.
    expected = [("GET", "123", {"fields": ",".join(fields)}), ("DELETE", "123", None)]
    assert [(call.method, call.endpoint, call.params) for call in check.rehearsed.calls] == expected
    assert [(call.method, call.endpoint, call.params) for call in check.real.calls] == expected


def test_connect_rehearsal_attaches_the_sources_read(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalog_feeds.connect_catalog_event_source,
        {"catalog_id": "123", "event_source_id": "78"}, _event_sources(PIXEL),
    )
    assert check.rehearsal["would_send"] == {
        "method": "POST", "path": "123/external_event_sources", "data": {"external_event_sources": ["78"]},
    }
    assert _attached(check.rehearsal) == {
        "previous": {"connected_event_source_ids": ["77"]}, "previous_complete": True, "missing_signals": [],
    }
    assert check.rehearsal["previous"] == check.real_result["previous"]


def test_connect_rehearsal_on_an_incomplete_list_says_so(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalog_feeds.connect_catalog_event_source,
        {"catalog_id": "123", "event_source_id": "78"}, _event_sources(PIXEL, {"name": "No id"}),
    )
    assert check.rehearsal["previous"] == {"connected_event_source_ids": ["77"]}
    assert check.rehearsal["previous_complete"] is False
    # The real response adds a second note saying the request "was sent"; the rehearsal keeps
    # only the note about the read.
    assert check.rehearsal["missing_signals"] == check.real_result["missing_signals"][:1]
    assert len(check.real_result["missing_signals"]) == 2
    assert "partial" in check.rehearsal["missing_signals"][0]


def test_connect_rehearsal_of_an_already_connected_source_sends_nothing(monkeypatch) -> None:
    answers = _event_sources(PIXEL, APP)
    real_graph = CannedGraph(monkeypatch, answers)
    real = run_tool(catalog_feeds.connect_catalog_event_source, {"catalog_id": "123", "event_source_id": "78"})
    assert real_graph.change_calls() == []
    graph = CannedGraph(monkeypatch, answers)
    rehearsal = run_tool(
        catalog_feeds.connect_catalog_event_source, {"catalog_id": "123", "event_source_id": "78", "dry_run": True}
    )
    graph.assert_nothing_left()
    assert rehearsal == {**real, "dry_run": True, "sent": False, "would_send": None}
    assert rehearsal["current"]["already_connected"] is True


def test_disconnect_rehearsal_attaches_the_source_and_the_list(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalog_feeds.disconnect_catalog_event_source,
        {"catalog_id": "123", "event_source_id": "77"}, _event_sources(PIXEL, APP),
    )
    assert check.rehearsal["would_send"] == {
        "method": "DELETE", "path": "123/external_event_sources", "data": {"external_event_sources": ["77"]},
    }
    assert _attached(check.rehearsal) == {
        "previous": {"connected_event_source_ids": ["77", "78"], "event_source": PIXEL},
        "previous_complete": True,
        "missing_signals": [],
    }
    assert check.rehearsal["previous"] == check.real_result["previous"]


def test_disconnect_rehearsal_of_a_source_not_read_on_an_incomplete_list(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalog_feeds.disconnect_catalog_event_source,
        {"catalog_id": "123", "event_source_id": "79"}, _event_sources(PIXEL, {"name": "No id"}),
    )
    assert check.rehearsal["previous"] == {"connected_event_source_ids": ["77"], "event_source": None}
    assert check.rehearsal["previous_complete"] is False
    assert check.rehearsal["missing_signals"] == check.real_result["missing_signals"][:1]
    assert len(check.real_result["missing_signals"]) == 2


# ---------------------------------------------------------------- test 4: off means off
# The requests and responses below are what these tools sent and returned before dry_run
# was added (checked by running these cases against catalogs.py and catalog_feeds.py at
# commit 63bdc94 when this test was written).

DETAIL_FIELDS = ",".join(catalogs.PRODUCT_DETAIL_FIELDS)
CATALOG_READ = "id,name,vertical,da_display_settings,default_image_url,fallback_image_url"
FEED_READ = "id,name,default_currency,deletion_enabled,delimiter,encoding,quoted_fields_mode,schedule,update_schedule,migrated_from_feed_id"
SOURCES_READ = ("GET", "123/external_event_sources", {"limit": 100, "fields": "id,name,source_type"}, None)

OFF_CASES = [
    (
        catalogs.create_catalog,
        {"business_id": "1", "name": "Shop", "params": {"partner_integration": {"external_access_token": PARTNER_TOKEN}}},
        CREATE_ANSWERS,
        [("POST", "1/owned_product_catalogs", None,
          {"name": "Shop", "vertical": "commerce", "partner_integration": {"external_access_token": PARTNER_TOKEN}})],
        {"ok": True, "action": "create_catalog", "target": {"business_id": "1"}, "validation_only": False,
         "created": {"id": "555"}},
    ),
    (
        catalogs.update_catalog,
        {"catalog_id": "123", "name": "New", "params": {"checkout_url": "https://shop.example/pay", "flag": True}},
        CATALOG_ANSWERS,
        [("GET", "123", {"fields": CATALOG_READ + ",checkout_urls"}, None),
         ("POST", "123", None, {"name": "New", "checkout_url": "https://shop.example/pay", "flag": True})],
        {"ok": True, "action": "update_catalog", "target": {"catalog_id": "123"},
         "previous": {"name": "Shop", "vertical": "commerce", "da_display_settings": None,
                      "default_image_url": "https://img.example/default.jpg", "fallback_image_url": None,
                      "checkout_urls": [{"country": "US", "url": "https://shop.example/checkout"}]},
         "current": {"name": "New", "checkout_url": "https://shop.example/pay", "flag": True},
         "previous_unavailable": {"flag": catalogs._UNREADABLE_PREVIOUS}},
    ),
    (
        catalogs.update_catalog,
        {"catalog_id": "123", "params": {"store_catalog_settings": {"page": "10"}}},
        {**CATALOG_ANSWERS, "GET 123": _projected(CATALOG, frozenset({"store_catalog_settings"}))},
        [("GET", "123", {"fields": CATALOG_READ + ",store_catalog_settings"}, None),
         ("GET", "123", {"fields": CATALOG_READ}, None),
         ("POST", "123", None, {"store_catalog_settings": {"page": "10"}})],
        {"ok": True, "action": "update_catalog", "target": {"catalog_id": "123"},
         "previous": {"name": "Shop", "vertical": "commerce", "da_display_settings": None,
                      "default_image_url": "https://img.example/default.jpg", "fallback_image_url": None},
         "current": {"store_catalog_settings": {"page": "10"}},
         "previous_unavailable": {
             "store_catalog_settings": catalogs._REFUSED_PREVIOUS.format(field="store_catalog_settings")}},
    ),
    (
        catalogs.create_catalog_product,
        {"catalog_id": "123", "retailer_id": "SKU-1", "name": "Mug", "price": 10, "currency": "usd",
         "url": "https://shop.example/mug", "image_url": "https://img.example/mug.jpg", "brand": "Acme"},
        CREATE_ANSWERS,
        [("POST", "123/products", None,
          {"retailer_id": "SKU-1", "name": "Mug", "price": 1000, "currency": "USD", "url": "https://shop.example/mug",
           "image_url": "https://img.example/mug.jpg", "availability": "in stock", "visibility": "staging",
           "allow_upsert": False, "brand": "Acme"})],
        {"ok": True, "action": "create_catalog_product", "target": {"catalog_id": "123", "retailer_id": "SKU-1"},
         "validation_only": False, "created": {"id": "556"}},
    ),
    (
        catalogs.update_catalog_product,
        {"product_id": "123", "price": 12.5, "params": {"custom_number_0": 5, "write_only": "x"}},
        PRODUCT_ANSWERS,
        [("GET", "123", {"fields": DETAIL_FIELDS + ",custom_number_0"}, None),
         ("POST", "123", None, {"price": 1250, "custom_number_0": 5, "write_only": "x"})],
        {"ok": True, "action": "update_catalog_product", "target": {"product_id": "123"},
         "previous": {"price": "$10.00", "custom_number_0": 4},
         "current": {"price": 12.5, "custom_number_0": 5, "write_only": "x"},
         "previous_unavailable": {"write_only": catalogs._UNREADABLE_PREVIOUS},
         "sent": {"price": 1250, "custom_number_0": 5, "write_only": "x"}},
    ),
    (
        catalogs.update_catalog_product,
        {"product_id": "123", "params": {"custom_number_0": 5}},
        {**PRODUCT_ANSWERS, "GET 123": _projected(PRODUCT, frozenset({"custom_number_0"}))},
        [("GET", "123", {"fields": DETAIL_FIELDS + ",custom_number_0"}, None),
         ("GET", "123", {"fields": DETAIL_FIELDS}, None),
         ("POST", "123", None, {"custom_number_0": 5})],
        {"ok": True, "action": "update_catalog_product", "target": {"product_id": "123"},
         "previous": {}, "current": {"custom_number_0": 5},
         "previous_unavailable": {"custom_number_0": catalogs._REFUSED_PREVIOUS.format(field="custom_number_0")},
         "sent": {"custom_number_0": 5}},
    ),
    (
        catalogs.delete_catalog_product,
        {"product_id": "123"},
        PRODUCT_ANSWERS,
        [("GET", "123", {"fields": DETAIL_FIELDS}, None), ("DELETE", "123", None, None)],
        {"ok": True, "action": "delete_catalog_product", "target": {"product_id": "123"},
         "previous": {key: value for key, value in PRODUCT.items() if key != "custom_number_0"},
         "current": {"deleted": True}, "result": {"success": True}},
    ),
    (
        catalogs.create_product_set,
        {"catalog_id": "123", "name": "All", "filter": "", "retailer_id": "SET-2"},
        CREATE_ANSWERS,
        [("POST", "123/product_sets", None, {"name": "All", "filter": {}, "retailer_id": "SET-2"})],
        {"ok": True, "action": "create_product_set", "target": {"catalog_id": "123"}, "validation_only": False,
         "created": {"id": "557"}},
    ),
    (
        catalogs.update_product_set,
        {"product_set_id": "123", "filter": '{"brand": {"eq": "Other"}}'},
        PRODUCT_SET_ANSWERS,
        [("GET", "123", {"fields": "id,name,filter,product_count,retailer_id"}, None),
         ("POST", "123", None, {"filter": {"brand": {"eq": "Other"}}})],
        {"ok": True, "action": "update_product_set", "target": {"product_set_id": "123"},
         "previous": {"filter": {"brand": {"eq": "Acme"}}, "product_count": 12},
         "current": {"filter": {"brand": {"eq": "Other"}}}},
    ),
    (
        catalogs.delete_product_set,
        {"product_set_id": "123"},
        PRODUCT_SET_ANSWERS,
        [("GET", "123", {"fields": "id,name,filter,product_count,retailer_id"}, None), ("DELETE", "123", None, None)],
        {"ok": True, "action": "delete_product_set", "target": {"product_set_id": "123"}, "previous": PRODUCT_SET,
         "current": {"deleted": True}, "result": {"success": True}},
    ),
    (
        catalog_feeds.create_product_feed,
        {"catalog_id": "123", "name": "Main", "schedule": SCHEDULE_WITH_LOGIN, "delimiter": ","},
        CREATE_ANSWERS,
        [("POST", "123/product_feeds", None,
          {"name": "Main", "schedule": {**SCHEDULE_WITH_LOGIN, "interval": "DAILY"}, "delimiter": "COMMA"})],
        {"ok": True, "action": "create_product_feed", "target": {"catalog_id": "123"}, "validation_only": False,
         "created": {"id": "558"}},
    ),
    (
        catalog_feeds.update_product_feed,
        {"feed_id": "123", "schedule": SCHEDULE_WITH_LOGIN, "params": {"file_name": "new.csv"}},
        FEED_ANSWERS,
        [("GET", "123", {"fields": FEED_READ + ",file_name"}, None),
         ("POST", "123", None, {"schedule": {**SCHEDULE_WITH_LOGIN, "interval": "DAILY"}, "file_name": "new.csv"})],
        {"ok": True, "action": "update_product_feed", "target": {"feed_id": "123"},
         "previous": {"schedule": {"interval": "DAILY", "url": "https://feeds.example/old.csv"}, "file_name": "old.csv"},
         "current": {"schedule": {**SCHEDULE_WITH_LOGIN, "interval": "DAILY", "password": "[redacted]"},
                     "file_name": "new.csv"},
         "previous_unavailable": {"schedule.password": "schedule passwords are never shown in responses"}},
    ),
    (
        catalog_feeds.delete_product_feed,
        {"feed_id": "123"},
        FEED_ANSWERS,
        [("GET", "123", {"fields": ",".join(catalog_feeds.FEED_FIELDS)}, None), ("DELETE", "123", None, None)],
        {"ok": True, "action": "delete_product_feed", "target": {"feed_id": "123"}, "previous": FEED,
         "current": {"deleted": True, "result": {"success": True}}},
    ),
    (
        catalog_feeds.create_feed_rule,
        {"feed_id": "123", "attribute": "color", "rule_type": "value_mapping_rule", "params": {"password": "Kennwort"}},
        CREATE_ANSWERS,
        [("POST", "123/rules", None,
          {"attribute": "color", "rule_type": "value_mapping_rule", "params": {"password": "Kennwort"}})],
        {"ok": True, "action": "create_feed_rule", "target": {"feed_id": "123"}, "validation_only": False,
         "created": {"id": "559"}},
    ),
    (
        catalog_feeds.delete_feed_rule,
        {"rule_id": "123"},
        RULE_ANSWERS,
        [("GET", "123", {"fields": "id,attribute,rule_type,params"}, None), ("DELETE", "123", None, None)],
        {"ok": True, "action": "delete_feed_rule", "target": {"rule_id": "123"}, "previous": RULE,
         "current": {"deleted": True, "result": {"success": True}}},
    ),
    (
        catalog_feeds.connect_catalog_event_source,
        {"catalog_id": "123", "event_source_id": "78"},
        _event_sources(PIXEL),
        [SOURCES_READ, ("POST", "123/external_event_sources", None, {"external_event_sources": ["78"]})],
        {"ok": True, "action": "connect_catalog_event_source", "target": {"catalog_id": "123", "event_source_id": "78"},
         "previous": {"connected_event_source_ids": ["77"]}, "current": {"connected_event_source_ids": ["77", "78"]},
         "previous_complete": True, "missing_signals": []},
    ),
    (
        catalog_feeds.connect_catalog_event_source,
        {"catalog_id": "123", "event_source_id": "77"},
        _event_sources(PIXEL),
        [SOURCES_READ],
        {"ok": True, "action": "connect_catalog_event_source", "target": {"catalog_id": "123", "event_source_id": "77"},
         "previous": {"connected_event_source_ids": ["77"]},
         "current": {"connected_event_source_ids": ["77"], "already_connected": True},
         "previous_complete": True, "missing_signals": []},
    ),
    (
        catalog_feeds.disconnect_catalog_event_source,
        {"catalog_id": "123", "event_source_id": "77"},
        _event_sources(PIXEL, APP),
        [SOURCES_READ, ("DELETE", "123/external_event_sources", None, {"external_event_sources": ["77"]})],
        {"ok": True, "action": "disconnect_catalog_event_source",
         "target": {"catalog_id": "123", "event_source_id": "77"},
         "previous": {"connected_event_source_ids": ["77", "78"], "event_source": PIXEL},
         "current": {"connected_event_source_ids": ["78"]}, "previous_complete": True, "missing_signals": []},
    ),
]


def test_every_tool_has_an_off_case() -> None:
    assert {tool.__name__ for tool, *_ in OFF_CASES} == set(CATALOG_TOOLS) | set(FEED_TOOLS)


@pytest.mark.parametrize("dry_run", ["absent", False])
@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "requests", "response"),
    OFF_CASES,
    ids=[f"{case[0].__name__}-{index}" for index, case in enumerate(OFF_CASES)],
)
def test_off_means_off(monkeypatch, tool, arguments, answers, requests, response, dry_run) -> None:
    graph = CannedGraph(monkeypatch, answers)
    called = arguments if dry_run == "absent" else {**arguments, "dry_run": dry_run}
    assert run_tool(tool, called) == response
    assert [(call.method, call.endpoint, call.params, call.data) for call in graph.calls] == requests
    assert [(call.method, call.endpoint) for call in graph.http] == [(method, path) for method, path, *_ in requests]


# ---------------------------------------------------------------- test 6: errors

ERROR_CASES = [
    (catalogs.create_catalog, {"business_id": "1", "name": " "}, {}, ValidationError),
    (catalogs.create_catalog, {"business_id": "1", "name": "Shop", "vertical": "cars"}, {}, ValidationError),
    (catalogs.create_catalog, {"business_id": "1", "name": "Shop",
                               "params": {"feed_url": f"https://u:{URL_PASSWORD}@x.example/f"}}, {}, ValidationError),
    (catalogs.update_catalog, {"catalog_id": "123"}, {}, ValidationError),
    (catalogs.update_catalog, {"catalog_id": "123", "name": "  "}, {}, ValidationError),
    (catalogs.update_catalog, {"catalog_id": "123", "name": "New"}, {"GET 123": Reply(404, {})}, NotFoundError),
    (catalogs.create_catalog_product, {"catalog_id": "123", "retailer_id": "S", "name": "M", "price": -1, "currency": "USD",
                                       "url": "https://a.example", "image_url": "https://b.example"}, {}, ValidationError),
    (catalogs.create_catalog_product, {"catalog_id": "123", "retailer_id": "S", "name": "M", "price": 1, "currency": "USD",
                                       "url": f"https://u:{URL_PASSWORD}@a.example", "image_url": "https://b.example"},
     {}, ValidationError),
    (catalogs.update_catalog_product, {"product_id": "123"}, {}, ValidationError),
    (catalogs.update_catalog_product, {"product_id": "123", "availability": "maybe"}, {}, ValidationError),
    (catalogs.delete_catalog_product, {"product_id": " "}, {}, ValidationError),
    (catalogs.delete_catalog_product, {"product_id": "123"}, {"GET 123": Reply(404, {})}, NotFoundError),
    (catalogs.create_product_set, {"catalog_id": "123", "name": "S", "filter": "not json"}, {}, ValidationError),
    (catalogs.update_product_set, {"product_set_id": "123"}, {}, ValidationError),
    (catalogs.delete_product_set, {"product_set_id": ""}, {}, ValidationError),
    (catalog_feeds.create_product_feed, {"catalog_id": "123", "name": " "}, {}, ValidationError),
    (catalog_feeds.create_product_feed, {"catalog_id": "123", "name": "Main", "feed_type": "boats"}, {}, ValidationError),
    (catalog_feeds.create_product_feed, {"catalog_id": "123", "name": "Main",
                                         "schedule": {**SCHEDULE, "url": f"https://feeduser:{URL_PASSWORD}@feeds.example/f.csv"}},
     {}, ValidationError),
    (catalog_feeds.update_product_feed, {"feed_id": "123"}, {}, ValidationError),
    (catalog_feeds.update_product_feed, {"feed_id": "123", "deletion_enabled": False},
     {"GET 123": _projected({**FEED, "deletion_enabled": True})}, ValidationError),
    (catalog_feeds.delete_product_feed, {"feed_id": " "}, {}, ValidationError),
    (catalog_feeds.delete_product_feed, {"feed_id": "123"}, {"GET 123": Reply(404, {})}, NotFoundError),
    (catalog_feeds.create_feed_rule, {"feed_id": "123", "attribute": "a", "rule_type": "other_rule", "params": {"a": "b"}},
     {}, ValidationError),
    (catalog_feeds.delete_feed_rule, {"rule_id": " "}, {}, ValidationError),
    (catalog_feeds.connect_catalog_event_source, {"catalog_id": "123", "event_source_id": " "}, {}, ValidationError),
    (catalog_feeds.disconnect_catalog_event_source, {"catalog_id": "123", "event_source_id": "79"},
     _event_sources(PIXEL), ValidationError),
]


@pytest.mark.parametrize(
    ("tool", "arguments", "answers", "error"),
    ERROR_CASES,
    ids=[f"{case[0].__name__}-{index}" for index, case in enumerate(ERROR_CASES)],
)
def test_a_refused_call_is_refused_the_same_way_in_a_rehearsal(monkeypatch, tool, arguments, answers, error) -> None:
    real_graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(error) as real:
        run_tool(tool, arguments)
    assert real_graph.change_calls() == []
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(error) as rehearsed:
        run_tool(tool, {**arguments, "dry_run": True})
    assert str(rehearsed.value) == str(real.value)
    assert graph.change_calls() == []
    graph.assert_nothing_left()
    assert [(call.endpoint, call.params) for call in graph.calls] == [(call.endpoint, call.params) for call in real_graph.calls]
    assert URL_PASSWORD not in str(rehearsed.value)


# ---------------------------------------------------------------- test 8 and the secrets decorators


@pytest.mark.parametrize(("tool", "arguments", "answers", "show"), CASES, ids=CASE_IDS)
def test_no_token_or_appsecret_proof_in_any_rehearsal(monkeypatch, tool, arguments, answers, show) -> None:
    monkeypatch.setenv("META_APP_SECRET", "test-app-secret")
    reload_settings()
    graph = CannedGraph(monkeypatch, answers)
    rehearsal = run_tool(tool, {**arguments, "dry_run": True})
    proofs = [call.params["appsecret_proof"] for call in graph.http]
    assert_no_secrets(rehearsal, "test-app-secret", *proofs, PARTNER_TOKEN, FEED_PASSWORD, URL_PASSWORD)


@pytest.mark.parametrize(
    "params",
    [
        {"partner_integration": {"external_access_token": PARTNER_TOKEN, "partner": "x"}},
        {"partner_integration": json.dumps({"external_access_token": PARTNER_TOKEN, "partner": "x"})},
    ],
    ids=["object", "json-text"],
)
@pytest.mark.parametrize("tool_name", ["create_catalog", "update_catalog"])
def test_catalog_token_is_masked_in_a_real_response_and_in_a_rehearsal(monkeypatch, tool_name, params) -> None:
    tool = getattr(catalogs, tool_name)
    arguments = {"business_id": "1", "name": "Shop", "params": params} if tool_name == "create_catalog" else {
        "catalog_id": "123", "params": params}
    answers = {**CREATE_ANSWERS, **CATALOG_ANSWERS}
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers, show=_shown_catalog)
    assert check.real.change_calls()[0].data["partner_integration"] == params["partner_integration"], "sent as given"
    assert_no_secrets(check.rehearsal, PARTNER_TOKEN)
    assert_no_secrets(check.real_result, PARTNER_TOKEN)
    shown = check.rehearsal["would_send"]["data"]["partner_integration"]
    if isinstance(shown, str):
        shown = json.loads(shown)
    assert shown == {"external_access_token": "[redacted]", "partner": "x"}


def test_catalog_url_password_read_from_meta_is_masked_in_a_real_response_and_in_a_rehearsal(monkeypatch) -> None:
    stored = {**PRODUCT, "url": f"https://shopper:{URL_PASSWORD}@shop.example/mug"}
    answers = {**PRODUCT_ANSWERS, "GET 123": _projected(stored)}
    check = assert_rehearsal_is_truthful(monkeypatch, catalogs.update_catalog_product,
                                         {"product_id": "123", "url": "https://shop.example/new"}, answers)
    assert check.rehearsal["previous"] == {"url": "https://shopper:[redacted]@shop.example/mug"}
    assert check.real_result["previous"] == check.rehearsal["previous"]
    check = assert_rehearsal_is_truthful(monkeypatch, catalogs.delete_catalog_product, {"product_id": "123"}, answers)
    assert check.rehearsal["previous"]["url"] == "https://shopper:[redacted]@shop.example/mug"
    assert_no_secrets(check.real_result, URL_PASSWORD)


def test_catalog_error_during_a_rehearsal_is_masked_as_in_a_real_call(monkeypatch) -> None:
    # Meta's error repeats the caller's token and a URL with a login; both calls hide them.
    message = f"Bad token {PARTNER_TOKEN} for https://shopper:{URL_PASSWORD}@shop.example/x"
    answers = {"GET 123": Reply(400, {"error": {"message": message, "code": 190}})}
    arguments = {"catalog_id": "123", "params": {"partner_integration": {"external_access_token": PARTNER_TOKEN}}}
    CannedGraph(monkeypatch, answers)
    with pytest.raises(MetaApiError) as real:
        run_tool(catalogs.update_catalog, arguments)
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(MetaApiError) as rehearsed:
        run_tool(catalogs.update_catalog, {**arguments, "dry_run": True})
    graph.assert_nothing_left()
    assert str(rehearsed.value) == str(real.value)
    for text in (str(real.value), str(rehearsed.value), repr(rehearsed.value.details)):
        assert PARTNER_TOKEN not in text and URL_PASSWORD not in text


@pytest.mark.parametrize(
    ("tool", "arguments", "answers"),
    [
        (catalog_feeds.create_product_feed,
         {"catalog_id": "123", "name": "Main", "schedule": SCHEDULE_WITH_LOGIN,
          "update_schedule": {**SCHEDULE, "username": "feeduser", "password": FEED_PASSWORD}},
         CREATE_ANSWERS),
        (catalog_feeds.update_product_feed,
         {"feed_id": "123", "schedule": SCHEDULE_WITH_LOGIN,
          "update_schedule": {**SCHEDULE, "username": "feeduser", "password": FEED_PASSWORD}},
         FEED_ANSWERS),
    ],
    ids=["create_product_feed", "update_product_feed"],
)
def test_feed_password_is_masked_in_a_real_response_and_in_a_rehearsal(monkeypatch, tool, arguments, answers) -> None:
    check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers, show=_shown_feed)
    sent = check.real.change_calls()[0].data
    assert sent["schedule"]["password"] == FEED_PASSWORD, "the real request carries the password"
    assert_no_secrets(check.rehearsal, FEED_PASSWORD)
    assert_no_secrets(check.real_result, FEED_PASSWORD)
    for key in ("schedule", "update_schedule"):
        shown = check.rehearsal["would_send"]["data"][key]
        assert shown["password"] == "[redacted]"
        # A feed host's username is shown, as in a real response and in create_product_feed_upload's dry run.
        assert shown["username"] == "feeduser"


def test_feed_password_in_params_is_masked_in_a_rehearsal(monkeypatch) -> None:
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalog_feeds.create_product_feed,
        {"catalog_id": "123", "name": "Main", "params": {"password": FEED_PASSWORD}}, CREATE_ANSWERS, show=_shown_feed,
    )
    assert check.rehearsal["would_send"]["data"] == {"name": "Main", "password": "[redacted]"}


def test_feed_error_during_a_rehearsal_is_masked_as_in_a_real_call(monkeypatch) -> None:
    # The pre-read fails with a Meta error that repeats the feed password and a URL with a login.
    message = f"Feed fetch failed with {FEED_PASSWORD} at ftp://feeduser:{URL_PASSWORD}@feeds.example/f.csv"
    answers = {"GET 123": Reply(400, {"error": {"message": message, "code": 1}})}
    arguments = {"feed_id": "123", "schedule": SCHEDULE_WITH_LOGIN}
    CannedGraph(monkeypatch, answers)
    with pytest.raises(MetaApiError) as real:
        run_tool(catalog_feeds.update_product_feed, arguments)
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(MetaApiError) as rehearsed:
        run_tool(catalog_feeds.update_product_feed, {**arguments, "dry_run": True})
    graph.assert_nothing_left()
    assert str(rehearsed.value) == str(real.value)
    for text in (str(real.value), str(rehearsed.value), repr(rehearsed.value.details)):
        assert FEED_PASSWORD not in text and URL_PASSWORD not in text


def test_feed_url_password_read_from_meta_is_masked_in_a_rehearsal(monkeypatch) -> None:
    stored = {**FEED, "schedule": {"interval": "DAILY", "url": f"ftp://feeduser:{URL_PASSWORD}@feeds.example/f.csv"}}
    answers = {**FEED_ANSWERS, "GET 123": _projected(stored)}
    for tool, arguments in (
        (catalog_feeds.update_product_feed, {"feed_id": "123", "schedule": SCHEDULE}),
        (catalog_feeds.delete_product_feed, {"feed_id": "123"}),
    ):
        check = assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers)
        assert check.rehearsal["previous"]["schedule"]["url"] == "ftp://feeduser:[redacted]@feeds.example/f.csv"
        assert check.real_result["previous"]["schedule"] == check.rehearsal["previous"]["schedule"]
        assert_no_secrets(check.rehearsal, URL_PASSWORD)


def test_feed_rule_params_are_a_data_map_in_a_rehearsal(monkeypatch) -> None:
    # A value mapping keyed "password" is product data and is shown as sent; a URL password is masked.
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalog_feeds.create_feed_rule,
        {"feed_id": "123", "attribute": "color", "rule_type": "value_mapping_rule", "params": {"password": "Kennwort"}},
        CREATE_ANSWERS,
    )
    assert check.rehearsal["would_send"]["data"]["params"] == {"password": "Kennwort"}
    check = assert_rehearsal_is_truthful(
        monkeypatch, catalog_feeds.create_feed_rule,
        {"feed_id": "123", "attribute": "image_link", "rule_type": "fallback_rule",
         "params": {"user_default_value": f"https://user:{URL_PASSWORD}@img.example/a.jpg"}},
        CREATE_ANSWERS, show=_shown_feed,
    )
    assert check.rehearsal["would_send"]["data"]["params"] == {
        "user_default_value": "https://user:[redacted]@img.example/a.jpg",
    }
    assert_no_secrets(check.rehearsal, URL_PASSWORD)


# ---------------------------------------------------------------- the input schema and the description

# Parameters, required parameters and defaults of each tool before dry_run was added.
BEFORE = {
    "connect_catalog_event_source": (["catalog_id", "event_source_id"], ["catalog_id", "event_source_id"], {}),
    "create_catalog": (["business_id", "name", "params", "vertical"], ["business_id", "name"],
                       {"params": None, "vertical": "commerce"}),
    "create_catalog_product": (
        ["allow_upsert", "availability", "brand", "catalog_id", "condition", "currency", "description", "image_url",
         "name", "params", "price", "retailer_id", "sale_price", "url", "visibility"],
        ["catalog_id", "currency", "image_url", "name", "price", "retailer_id", "url"],
        {"allow_upsert": False, "availability": "in stock", "brand": None, "condition": None, "description": None,
         "params": None, "sale_price": None, "visibility": "staging"},
    ),
    "create_feed_rule": (["attribute", "feed_id", "params", "rule_type"], ["attribute", "feed_id", "params", "rule_type"], {}),
    "create_product_feed": (
        ["catalog_id", "country", "default_currency", "deletion_enabled", "delimiter", "encoding", "feed_type",
         "file_name", "ingestion_source_type", "name", "override_type", "override_value", "params", "primary_feed_ids",
         "quoted_fields_mode", "schedule", "update_schedule"],
        ["catalog_id", "name"],
        {"country": None, "default_currency": None, "deletion_enabled": None, "delimiter": None, "encoding": None,
         "feed_type": None, "file_name": None, "ingestion_source_type": None, "override_type": None,
         "override_value": None, "params": None, "primary_feed_ids": None, "quoted_fields_mode": None,
         "schedule": None, "update_schedule": None},
    ),
    "create_product_set": (["catalog_id", "filter", "name", "params", "retailer_id"], ["catalog_id", "filter", "name"],
                           {"params": None, "retailer_id": None}),
    "delete_catalog_product": (["product_id"], ["product_id"], {}),
    "delete_feed_rule": (["rule_id"], ["rule_id"], {}),
    "delete_product_feed": (["feed_id"], ["feed_id"], {}),
    "delete_product_set": (["product_set_id"], ["product_set_id"], {}),
    "disconnect_catalog_event_source": (["catalog_id", "event_source_id"], ["catalog_id", "event_source_id"], {}),
    "update_catalog": (["catalog_id", "name", "params"], ["catalog_id"], {"name": None, "params": None}),
    "update_catalog_product": (
        ["availability", "brand", "condition", "currency", "description", "image_url", "name", "params", "price",
         "product_id", "sale_price", "url", "visibility"],
        ["product_id"],
        {"availability": None, "brand": None, "condition": None, "currency": None, "description": None,
         "image_url": None, "name": None, "params": None, "price": None, "sale_price": None, "url": None,
         "visibility": None},
    ),
    "update_product_feed": (
        ["default_currency", "deletion_enabled", "delimiter", "encoding", "feed_id", "name", "params",
         "quoted_fields_mode", "schedule", "update_schedule"],
        ["feed_id"],
        {"default_currency": None, "deletion_enabled": None, "delimiter": None, "encoding": None, "name": None,
         "params": None, "quoted_fields_mode": None, "schedule": None, "update_schedule": None},
    ),
    "update_product_set": (["filter", "name", "product_set_id", "retailer_id"], ["product_set_id"],
                           {"filter": None, "name": None, "retailer_id": None}),
}


@pytest.mark.parametrize("name", CATALOG_TOOLS + FEED_TOOLS)
def test_schema_shows_dry_run_as_optional_boolean_and_other_parameters_unchanged(name) -> None:
    tool = REGISTERED[name]
    properties = tool.parameters["properties"]
    assert properties["dry_run"] == {"default": False, "type": "boolean"}
    assert "dry_run" not in tool.parameters["required"]
    assert list(properties)[-1] == "dry_run"
    names, required, defaults = BEFORE[name]
    assert sorted(set(properties) - {"dry_run"}) == names
    assert sorted(tool.parameters["required"]) == required
    assert {key: value["default"] for key, value in properties.items() if "default" in value and key != "dry_run"} == defaults
    # The secrets decorator stays outermost, directly under the registration, and rehearsable under it.
    module = catalogs if name in CATALOG_TOOLS else catalog_feeds
    function = getattr(module, name)
    assert tool.fn is function
    assert function.__wrapped__.__rehearsable__ is True
    assert function.__wrapped__ is not function


@pytest.mark.parametrize("name", CATALOG_TOOLS + FEED_TOOLS)
def test_description_states_what_dry_run_does(name) -> None:
    sentence = (
        "dry_run reads the object and deletes nothing." if name in DELETE_TOOLS
        else "dry_run returns what would be sent and sends nothing."
    )
    assert REGISTERED[name].description.endswith(" " + sentence)
    assert REGISTERED[name].description.count("dry_run") == 1
