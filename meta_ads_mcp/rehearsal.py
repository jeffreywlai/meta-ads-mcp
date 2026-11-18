"""Rehearsals: run a write tool with dry_run=True so that it sends no change to Meta.

Every request this server sends to Meta goes through ``GraphAPIClient.request``, which
calls ``guard`` after its local checks and before it resolves a token. While a rehearsal
is on, ``guard`` lets GET requests through (a tool still reads what it needs to build its
request) and stops every other request: it records the request and raises
``RehearsalStop``. The ``rehearsable`` decorator turns the rehearsal on for a call made
with ``dry_run=True`` and builds the response from what was recorded.

Usage, directly under the tool registration (or under a decorator that must see the
rehearsal's response, such as a secret-masking one)::

    @mcp_server.tool()
    @rehearsable
    async def delete_thing(thing_id: str, dry_run: bool = False) -> dict:
        ...

A tool that sends more than one change request says what follows the first:
``@rehearsable(later_requests="...")``. A tool whose requests carry data that must not be
shown back passes ``show=``, a function applied to each recorded request before it is
returned. Inside a tool, ``attach(previous=...)`` adds what the tool read to the
rehearsal's response, and ``rehearsing()`` says whether a rehearsal is on.

The state lives in a context variable, so it belongs to one call: a rehearsal and a real
call running at the same time do not affect each other. A task the tool starts inherits
the rehearsal; a thread started without copying the context (``loop.run_in_executor``)
does not, and a write sent from such a thread is not stopped.
"""

from __future__ import annotations

import copy
import functools
import inspect
import re
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from meta_ads_mcp.errors import ValidationError

DEFAULT_GRAPH_HOST = "graph.facebook.com"
MAX_LISTED_REQUESTS = 20

# Keys the rehearsal response sets itself; attach() refuses them.
_RESERVED_KEYS = frozenset(
    {
        "ok",
        "action",
        "dry_run",
        "sent",
        "would_send",
        "requests",
        "requests_total",
        "later_requests",
        "message",
    }
)


class RehearsalStop(BaseException):
    """Raised by the guard to stop a change request during a rehearsal.

    A subclass of BaseException, not Exception, so a tool that catches Exception
    around a write (to add context or try another route) does not take a rehearsal
    for a failure. The rehearsable decorator catches it; a caller never sees it.
    """


@dataclass
class _Rehearsal:
    """What one rehearsal has recorded so far."""

    requests: list[dict[str, Any]] = field(default_factory=list)
    attached: dict[str, Any] = field(default_factory=dict)
    finished: bool = False


_CURRENT: ContextVar[_Rehearsal | None] = ContextVar("meta_ads_rehearsal", default=None)


def rehearsing() -> bool:
    """Whether a rehearsal is on for the current call."""
    return _CURRENT.get() is not None


def attach(**fields: Any) -> None:
    """Add fields (such as previous=...) to the rehearsal's response. Does nothing when no rehearsal is on."""
    state = _CURRENT.get()
    if state is None:
        return
    reserved = _RESERVED_KEYS.intersection(fields)
    if reserved:
        raise ValueError(f"attach() cannot set {sorted(reserved)}: the rehearsal response sets them.")
    state.attached.update(fields)


# Fields that authenticate a request. A caller can put one in a tool's params; the real
# response never shows it, so a rehearsal does not either. As a field name, only the
# request's own fields are looked at: deeper down, the same name is the caller's data (a key
# in a feed rule's mapping, for example), which a rehearsal must show as it would be sent.
_AUTH_FIELDS = frozenset({"access_token", "appsecret_proof", "client_secret"})
_HIDDEN = "[redacted]"


# The same three names written into text as name=value, as in the query of a web address
# (an image address that carries access_token=..., for example). The value runs to the next
# separator. Only the value is replaced, so the rest of the address is shown as it would be sent.
_AUTH_NAMES = r"(?:access_token|appsecret_proof|client_secret)"
_AUTH_IN_TEXT = re.compile(rf"(?i)(?<![A-Za-z0-9_])({_AUTH_NAMES}=)[^&#;\s\"'<>\\]+")
# The same inside an address that is itself percent-encoded into another one's query.
_AUTH_IN_ENCODED_TEXT = re.compile(
    rf"(?i)((?:%3F|%26|^){_AUTH_NAMES}%3D)(?:(?!%26|%23)[^&#;\s\"'<>\\])+"
)


def _without_auth_in_text(value: Any) -> Any:
    """A copy with every authentication value written into text, at any depth, replaced."""
    if isinstance(value, str):
        shown = _AUTH_IN_TEXT.sub(lambda match: match.group(1) + _HIDDEN, value)
        return _AUTH_IN_ENCODED_TEXT.sub(lambda match: match.group(1) + _HIDDEN, shown)
    if isinstance(value, dict):
        return {key: _without_auth_in_text(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_auth_in_text(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_without_auth_in_text(item) for item in value)
    return value


def _without_auth_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """The request's fields with the value of each authentication field replaced."""
    return {
        key: _HIDDEN if isinstance(key, str) and key.strip().lower() in _AUTH_FIELDS else _without_auth_in_text(value)
        for key, value in fields.items()
    }


def _copied(value: Any) -> Any:
    """A copy of what the tool passed, so a later change to its dict does not change the record."""
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - a value that cannot be deep-copied is recorded as passed
        return dict(value) if isinstance(value, dict) else value


def _shown_fields(fields: Any) -> Any:
    """A copy of a request's data or params as a rehearsal shows it."""
    copied = _copied(fields)
    return _without_auth_fields(copied) if isinstance(copied, dict) else copied


def _file_summary(value: Any) -> dict[str, Any]:
    """A file's name, size and content type, never its contents."""
    name: Any = None
    content: Any = value
    content_type: Any = None
    if isinstance(value, (tuple, list)):
        name = value[0] if len(value) > 0 else None
        content = value[1] if len(value) > 1 else None
        content_type = value[2] if len(value) > 2 else None
    else:
        name = getattr(value, "name", None)
    size: int | None = None
    if isinstance(content, (bytes, bytearray, memoryview)):
        size = len(content)
    elif isinstance(content, str):
        size = len(content.encode())
    else:
        try:
            position = content.tell()
            content.seek(0, 2)
            size = content.tell()
            content.seek(position)
        except Exception:  # noqa: BLE001 - an unreadable size is left out, never guessed
            size = None
    summary: dict[str, Any] = {"file_name": name if isinstance(name, str) else None, "size_bytes": size}
    if isinstance(content_type, str):
        summary["content_type"] = content_type
    return summary


def guard(
    method: str,
    endpoint: str,
    *,
    params: dict[str, Any] | None,
    data: dict[str, Any] | None,
    files: dict[str, Any] | None,
    base_url: str | None,
) -> None:
    """Stop a change request while a rehearsal is on; let everything else through.

    Called by GraphAPIClient.request after its local checks and before a token is
    resolved, so nothing recorded can hold the access token or appsecret_proof.
    """
    state = _CURRENT.get()
    if state is None or method.upper() == "GET":
        return
    if not state.finished:
        record: dict[str, Any] = {
            "method": method.upper(),
            "path": endpoint.strip("/"),
            "data": _shown_fields(data) if data is not None else {},
        }
        if params:
            record["params"] = _shown_fields(params)
        if files:
            record["files"] = {str(key): _file_summary(value) for key, value in files.items()}
        host = urlsplit(base_url).hostname if base_url else None
        if host and host != DEFAULT_GRAPH_HOST:
            record["host"] = host
        state.requests.append(record)
    raise RehearsalStop()


def _message(tool_name: str) -> str:
    return (
        f"Nothing was changed at Meta. would_send is the first change request {tool_name} "
        "would send for these arguments."
    )


def _response(
    tool_name: str,
    state: _Rehearsal,
    *,
    later_requests: str | None,
    show: Callable[[dict[str, Any]], dict[str, Any]] | None,
) -> dict[str, Any]:
    shown = [show(copy.deepcopy(request)) if show else request for request in state.requests]
    response: dict[str, Any] = {
        "ok": True,
        "action": tool_name,
        "dry_run": True,
        "sent": False,
        "would_send": shown[0],
    }
    if len(shown) > 1:
        response["requests"] = shown[:MAX_LISTED_REQUESTS]
        if len(shown) > MAX_LISTED_REQUESTS:
            response["requests_total"] = len(shown)
    response.update(state.attached)
    if later_requests:
        response["later_requests"] = later_requests
    response["message"] = _message(tool_name)
    return response


def _finished_without_change(result: Any, state: _Rehearsal) -> Any:
    """The tool's own response, marked as a rehearsal that found nothing to send."""
    if not isinstance(result, dict):
        return result
    marked = dict(result)
    for key, value in state.attached.items():
        marked.setdefault(key, value)
    marked.update({"dry_run": True, "sent": False, "would_send": None})
    return marked


_MISPLACED_OPTION = (
    "dry_run and validate_only are options of the tool, not fields Meta reads, so they cannot go inside "
    "params. Pass dry_run as the tool's own argument. Nothing was sent."
)


def _asks_inside_params(params: Any) -> bool:
    """Whether a params map carries dry_run or validate_only, which would be sent on to Meta as a field."""
    return isinstance(params, dict) and any(
        isinstance(key, str) and key.strip().lower() in {"dry_run", "validate_only"} for key in params
    )


def rehearsable(
    fn: Callable[..., Awaitable[Any]] | None = None,
    *,
    later_requests: str | None = None,
    show: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    params_are_data: bool = False,
) -> Any:
    """Make an async tool honour dry_run: with dry_run=True it sends no change and says what it would send.

    The tool must declare ``dry_run: bool = False``. With dry_run false or absent the
    tool runs exactly as written. With dry_run=True a rehearsal is turned on for the
    call. If a rehearsal is already on (one tool calling another), the call runs
    straight through under it. dry_run must be a bool in a direct Python call: any
    other value is refused, so that a value such as "true" cannot send a real change.
    A dry_run or validate_only key inside the tool's params argument is refused too,
    whatever dry_run itself says: it would be sent to Meta as a field and the change
    would be real. params_are_data=True turns that check off for a tool whose params
    is a map of the caller's own data keys, not of Graph fields.
    """

    def decorate(function: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        if not inspect.iscoroutinefunction(function):
            raise TypeError(f"{function.__name__}: rehearsable needs an async function.")
        signature = inspect.signature(function)
        parameter = signature.parameters.get("dry_run")
        if parameter is None or parameter.default is not False:
            raise TypeError(f"{function.__name__}: a rehearsable tool must declare dry_run: bool = False.")
        tool_name = function.__name__

        @functools.wraps(function)
        async def tool(*args: Any, **kwargs: Any) -> Any:
            if _CURRENT.get() is not None:
                return await function(*args, **kwargs)
            try:
                bound = signature.bind_partial(*args, **kwargs)
            except TypeError:
                # Let the tool raise its own error for arguments that do not fit.
                return await function(*args, **kwargs)
            dry_run = bound.arguments.get("dry_run", False)
            if not isinstance(dry_run, bool):
                raise ValidationError("dry_run must be true or false.")
            if not params_are_data and _asks_inside_params(bound.arguments.get("params")):
                raise ValidationError(_MISPLACED_OPTION)
            if not dry_run:
                return await function(*args, **kwargs)

            state = _Rehearsal()
            token = _CURRENT.set(state)
            try:
                try:
                    result = await function(*args, **kwargs)
                except (RehearsalStop, Exception):
                    # Built from the record, not from what reached here: a tool that turned
                    # the stop into another error still attempted the change recorded.
                    if not state.requests:
                        raise
                    return _response(tool_name, state, later_requests=later_requests, show=show)
                if state.requests:
                    return _response(tool_name, state, later_requests=later_requests, show=show)
                return _finished_without_change(result, state)
            finally:
                state.finished = True
                _CURRENT.reset(token)

        tool.__rehearsable__ = True  # type: ignore[attr-defined]
        return tool

    if fn is not None:
        return decorate(fn)
    return decorate
