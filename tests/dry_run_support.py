"""Shared support for testing dry_run (rehearsals) on write tools.

Import this module first in a test file, before anything from ``meta_ads_mcp``: on import
it blocks outgoing HTTP (``httpx.AsyncClient``/``httpx.Client`` ``request`` and ``send``
raise), imports the server, and then restores httpx so other test modules keep their own
fakes. To block HTTP again in every test, import the ``no_http`` fixture into the test
module (``from dry_run_support import no_http``) and add
``pytestmark = pytest.mark.usefixtures("no_http")``.

What it provides
----------------

``CannedGraph(monkeypatch, answers)``
    Runs the real ``GraphAPIClient.request`` (so the rehearsal guard runs exactly as in
    production) against canned answers given at the HTTP layer. It records:

    * ``calls``: every call to ``GraphAPIClient.request``, in order, as ``Call`` objects
      (method, endpoint, params, data, files, base_url), whether or not the request then
      left the process. A change request stopped by a rehearsal is recorded here too.
    * ``http``: every request that reached ``httpx.AsyncClient.request`` or ``.send``, as
      ``HttpCall`` objects (method, url, endpoint, params, data). This is below the guard,
      so it also sees a write that did not go through ``GraphAPIClient.request``.
    * ``unanswered``: requests that reached httpx with no canned answer. They fail the
      request with an error and are listed so a check can fail loudly.

    ``answers`` maps ``"METHOD endpoint"`` (the endpoint as the tool passes it, without the
    host, version or leading slash, e.g. ``"GET 123"``, ``"POST act_123/adsets"``) to one of:
    a JSON value (dict, list or bool) returned with status 200; ``Reply(status, body)``; or
    a function taking the ``HttpCall`` and returning either of those. A key ``"*"`` answers
    anything not listed.

    ``graph.change_calls()`` lists the recorded non-GET calls; ``graph.assert_nothing_left()``
    asserts that no non-GET request reached httpx and that every request was answered.

``run_tool(tool, arguments)``
    Runs an async tool (the module-level function, which is what ``@mcp_server.tool()``
    returns) in a fresh event loop and returns its result.

``assert_rehearsal_is_truthful(monkeypatch, tool, arguments, answers, *, show=None)``
    The design's tests 2 and 3 in one call. It runs the tool once for real and once with
    ``dry_run=True`` against the same canned answers, then asserts that the rehearsal sent
    nothing but GETs to the HTTP layer, that it is marked ``dry_run: true, sent: false``,
    and that ``would_send`` equals the first change request the real run passed to
    ``GraphAPIClient.request`` (after ``show`` when the tool uses ``show=``). It also checks
    that no access token or appsecret_proof appears in the rehearsal. It returns a
    ``RehearsalCheck`` with both results and both call records for further assertions
    (``previous``, ``later_requests`` and so on).

``would_send_of(call)``
    The ``would_send`` form of a recorded call: method, path, data, and params, files and
    host only when present. ``assert_rehearsal_is_truthful`` compares against this.

``assert_no_secrets(value, *extra)``
    Asserts the test access token, ``appsecret_proof`` and any extra strings do not appear
    anywhere in a response.

Example::

    from dry_run_support import assert_rehearsal_is_truthful   # first import in the file
    from meta_ads_mcp.tools import campaigns

    def test_delete_campaign_rehearsal(monkeypatch):
        check = assert_rehearsal_is_truthful(
            monkeypatch,
            campaigns.delete_campaign,
            {"campaign_id": "123"},
            {"GET 123": {"id": "123", "name": "Spring", "status": "PAUSED"},
             "DELETE 123": {"success": True}},
        )
        assert check.rehearsal["previous"]["name"] == "Spring"

Points to watch
---------------

* Call the tool as the module-level function. Tests that replace ``get_graph_api_client``
  with a fake client bypass ``GraphAPIClient.request`` and therefore the guard: under such
  a fake, ``dry_run=True`` stops nothing. Use ``CannedGraph`` for every rehearsal test.
* The truthfulness check needs the real run to make at least one change request. For an
  argument set where the tool sends nothing, call the tool with ``dry_run=True`` yourself
  and check ``would_send is None``.
* Canned answers are shared by both runs. A tool whose rehearsal makes extra reads (the
  delete tools read the object first) needs an answer for that read too.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx


def _refuse_http(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("A dry_run test tried an outgoing HTTP request with no canned answer in place.")


async def _refuse_http_async(*_args: Any, **_kwargs: Any) -> Any:
    _refuse_http()


_HTTP_METHODS = [
    (httpx.AsyncClient, "request", _refuse_http_async),
    (httpx.AsyncClient, "send", _refuse_http_async),
    (httpx.Client, "request", _refuse_http),
    (httpx.Client, "send", _refuse_http),
]


@contextmanager
def network_blocked() -> Iterator[None]:
    """Block outgoing HTTP for the duration of the block, then put httpx back as it was."""
    originals = [(owner, name, getattr(owner, name)) for owner, name, _ in _HTTP_METHODS]
    for owner, name, blocker in _HTTP_METHODS:
        setattr(owner, name, blocker)
    try:
        yield
    finally:
        for owner, name, original in originals:
            setattr(owner, name, original)


# Block outgoing HTTP while the server is imported; restored after the imports.
with network_blocked():
    import pytest

    from meta_ads_mcp import stdio  # noqa: F401 - import registers all tools
    from meta_ads_mcp.graph_api import GraphAPIClient
    from meta_ads_mcp.rehearsal import DEFAULT_GRAPH_HOST, _file_summary

TEST_ACCESS_TOKEN = "test-token"  # set by tests/conftest.py


@pytest.fixture
def no_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every outgoing HTTP request fail for the test (CannedGraph replaces this with canned answers)."""
    for owner, name, blocker in _HTTP_METHODS:
        monkeypatch.setattr(owner, name, blocker)


@dataclass(frozen=True)
class Reply:
    """A canned HTTP answer with a status other than 200, or a body that is not a dict."""

    status: int
    body: Any


@dataclass
class Call:
    """One call to GraphAPIClient.request, with the arguments as the tool passed them."""

    method: str
    endpoint: str
    params: dict[str, Any] | None
    data: dict[str, Any] | None
    files: dict[str, Any] | None
    base_url: str | None

    @property
    def is_change(self) -> bool:
        return self.method.upper() != "GET"


@dataclass
class HttpCall:
    """One request that reached httpx."""

    method: str
    url: str
    endpoint: str
    host: str | None
    params: Any
    data: Any


def _endpoint_of(url: str) -> tuple[str, str | None]:
    """The Graph endpoint of a URL (host and version removed) and its host."""
    parts = urlsplit(url)
    segments = [segment for segment in parts.path.split("/") if segment]
    if segments and re.fullmatch(r"v\d+(\.\d+)?", segments[0]):
        segments = segments[1:]
    return "/".join(segments), parts.hostname


def _copy(value: Any) -> Any:
    """A copy as the guard makes it, so a tool changing its dict afterwards does not change the record."""
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - recorded as passed when it cannot be copied
        return dict(value) if isinstance(value, dict) else value


class CannedGraph:
    """Real GraphAPIClient.request against canned HTTP answers, recording every call."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> None:
        self.answers = dict(answers)
        self.calls: list[Call] = []
        self.http: list[HttpCall] = []
        self.unanswered: list[str] = []
        # A second CannedGraph in the same test wraps the real function, not the first one's
        # recorder, so each records only its own run.
        original_request = getattr(GraphAPIClient.request, "real_request", GraphAPIClient.request)
        graph = self

        async def recording_request(client: GraphAPIClient, method: str, endpoint: str, **kwargs: Any) -> Any:
            files = kwargs.get("files")
            graph.calls.append(
                Call(
                    method=method.upper(),
                    endpoint=endpoint.strip("/"),
                    params=_copy(kwargs.get("params")),
                    data=_copy(kwargs.get("data")),
                    files=dict(files) if files else None,
                    base_url=kwargs.get("base_url"),
                )
            )
            return await original_request(client, method, endpoint, **kwargs)

        recording_request.real_request = original_request  # type: ignore[attr-defined]

        async def answer_request(client: Any, method: str, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
            return graph._answer(str(method), str(url), kwargs.get("params"), kwargs.get("data"))

        async def answer_send(client: Any, request: httpx.Request, *args: Any, **kwargs: Any) -> httpx.Response:
            return graph._answer(request.method, str(request.url), dict(request.url.params), None)

        monkeypatch.setattr(GraphAPIClient, "request", recording_request)
        monkeypatch.setattr(httpx.AsyncClient, "request", answer_request)
        monkeypatch.setattr(httpx.AsyncClient, "send", answer_send)
        monkeypatch.setattr(httpx.Client, "request", _refuse_http)
        monkeypatch.setattr(httpx.Client, "send", _refuse_http)

    def _answer(self, method: str, url: str, params: Any, data: Any) -> httpx.Response:
        endpoint, host = _endpoint_of(url)
        call = HttpCall(method=method.upper(), url=url.split("?")[0], endpoint=endpoint, host=host,
                        params=_copy(params), data=_copy(data))
        self.http.append(call)
        key = f"{call.method} {endpoint}"
        answer = self.answers.get(key, self.answers.get("*", _MISSING))
        if answer is _MISSING:
            self.unanswered.append(key)
            raise AssertionError(f"No canned answer for {key}")
        if callable(answer):
            answer = answer(call)
        status, body = (answer.status, answer.body) if isinstance(answer, Reply) else (200, answer)
        return httpx.Response(status, json=body, request=httpx.Request(call.method, url))

    def change_calls(self) -> list[Call]:
        """The recorded calls to GraphAPIClient.request whose method is not GET."""
        return [call for call in self.calls if call.is_change]

    def assert_nothing_left(self) -> None:
        """No request other than GET reached the HTTP layer, and every request was answered."""
        left = [f"{call.method} {call.endpoint}" for call in self.http if call.method != "GET"]
        assert not left, f"Change requests reached the HTTP layer: {left}"
        assert not self.unanswered, f"Requests with no canned answer: {self.unanswered}"


_MISSING = object()


def run_tool(tool: Callable[..., Any], arguments: dict[str, Any]) -> Any:
    """Run an async tool with keyword arguments in a fresh event loop."""
    return asyncio.run(tool(**arguments))


def would_send_of(call: Call) -> dict[str, Any]:
    """The would_send form of a recorded call: method, path, data; params, files, host when present."""
    shown: dict[str, Any] = {"method": call.method.upper(), "path": call.endpoint, "data": call.data or {}}
    if call.params:
        shown["params"] = call.params
    if call.files:
        shown["files"] = {str(key): _file_summary(value) for key, value in call.files.items()}
    host = urlsplit(call.base_url).hostname if call.base_url else None
    if host and host != DEFAULT_GRAPH_HOST:
        shown["host"] = host
    return shown


def assert_no_secrets(value: Any, *extra: str) -> None:
    """The test access token, appsecret_proof and every extra string are absent from value."""
    text = json.dumps(value, default=repr)
    for secret in (TEST_ACCESS_TOKEN, "appsecret_proof", *extra):
        assert secret not in text, f"{secret!r} appears in the response"


@dataclass
class RehearsalCheck:
    """Both runs of assert_rehearsal_is_truthful, for further assertions."""

    real_result: Any
    rehearsal: dict[str, Any]
    real: CannedGraph
    rehearsed: CannedGraph
    expected_would_send: dict[str, Any] = field(default_factory=dict)


# Fields that hold an amount of money, in a request or in what a tool read. base_price_amount (hotels)
# is left out: Meta does not state its unit.
_AMOUNT_FIELD = re.compile(r"(^|_)(budget|bid_amount|spend_cap|price)s?$|^(sale_)?price_amount$")


def shows_an_amount(value: Any, field: str = "") -> bool:
    """Whether a money field holds a number at any depth. Text such as "$10.00" states its own unit."""
    if isinstance(value, str) and value.lstrip().startswith("{"):
        value = json.loads(value)  # a product set filter, which Meta can return as JSON text
    if isinstance(value, dict):
        return any(shows_an_amount(item, field if _AMOUNT_FIELD.search(field) else str(key)) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(shows_an_amount(item, field) for item in value)
    return isinstance(value, (int, float)) and _AMOUNT_FIELD.search(field) is not None


def assert_rehearsal_is_truthful(
    monkeypatch: pytest.MonkeyPatch,
    tool: Callable[..., Any],
    arguments: dict[str, Any],
    answers: dict[str, Any],
    *,
    show: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> RehearsalCheck:
    """Run the tool for real and with dry_run=True on the same answers; assert tests 2 and 3 of the design.

    Test 2 (nothing leaves): the rehearsal sent no request other than GET to the HTTP layer.
    Test 3 (the rehearsal is truthful): would_send equals the first change request the real
    run passed to GraphAPIClient.request, after show when given. Every amount shown must come
    with its unit (without it, 1250 beside 50.0 reads as a raise), and no note may say that
    the change was made.
    """
    assert "dry_run" not in arguments, "pass the arguments without dry_run; the check adds it"
    real = CannedGraph(monkeypatch, answers)
    real_result = run_tool(tool, arguments)
    changes = real.change_calls()
    assert changes, f"{tool.__name__} made no change request for these arguments; nothing to compare"
    assert not real.unanswered, f"Requests with no canned answer in the real run: {real.unanswered}"

    rehearsed = CannedGraph(monkeypatch, answers)
    rehearsal = run_tool(tool, {**arguments, "dry_run": True})
    rehearsed.assert_nothing_left()

    expected = would_send_of(changes[0])
    if show is not None:
        expected = show(expected)
    assert isinstance(rehearsal, dict)
    assert rehearsal["ok"] is True
    assert rehearsal["action"] == tool.__name__
    assert rehearsal["dry_run"] is True
    assert rehearsal["sent"] is False
    assert rehearsal["would_send"] == expected
    shown = [expected["data"], rehearsal.get("previous")]
    assert rehearsal.get("money_units") or not shows_an_amount(shown), f"an amount without its unit: {shown}"
    notes = json.dumps({
        key: value for key, value in rehearsal.items() if key not in {"would_send", "requests", "previous", "message"}
    })
    assert not re.search(r"\b(was|were) (still )?(sent|changed|updated)\b|\b(replaced|added|removed)\b", notes), notes
    assert rehearsal["message"].startswith("Nothing was changed at Meta.")
    assert_no_secrets(rehearsal)
    return RehearsalCheck(
        real_result=real_result,
        rehearsal=rehearsal,
        real=real,
        rehearsed=rehearsed,
        expected_would_send=expected,
    )
