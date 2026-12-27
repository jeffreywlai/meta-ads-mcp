"""Every tool that changes something can be rehearsed, and a new one cannot be added without it.

A write tool is one the read-only gate blocks. Each must take `dry_run` or
`validate_only`, except the token tools named below. A tool that takes `dry_run`
must either go through the shared guard (`meta_ads_mcp.rehearsal.rehearsable`,
which stops change requests in `GraphAPIClient.request`) or be one of the older
tools named below that return their own rehearsal before sending anything.
"""

from __future__ import annotations

from dry_run_support import no_http  # noqa: F401  (first import: blocks outgoing HTTP, then imports the server)

import pytest

from meta_ads_mcp.coordinator import mcp_server
from meta_ads_mcp.read_only import read_only_tool_names

pytestmark = pytest.mark.usefixtures("no_http")

# These change no ad object: they exchange or issue access tokens. A rehearsal would
# have nothing to show but the request for a token.
NO_REHEARSAL = {
    "exchange_code_for_token",
    "generate_system_user_token",
    "refresh_to_long_lived_token",
}

# Tools that had dry_run before the shared guard existed. Each returns its own
# rehearsal response before it sends anything and is tested in its own test file.
OWN_DRY_RUN = {
    "batch_update_catalog_products",
    "create_ab_test",
    "create_ad_creative_from_inputs",
    "create_product_feed_upload",
    "delete_ad_image",
    "duplicate_ad",
    "duplicate_adset",
    "duplicate_campaign",
    "set_catalog_access",
    "update_ad_creative_enhancements",
    "update_feed_rule",
    "upload_ad_video",
}

# Tools whose rehearsal is a request Meta checks without applying.
VALIDATE_ONLY = {
    "boost_instagram_post",
    "create_ad",
    "create_ad_set",
    "create_campaign",
    "update_ad",
    "update_adset",
}


def _tools() -> dict[str, object]:
    return {
        tool.name: tool
        for tool in mcp_server.local_provider._components.values()
        if hasattr(tool, "parameters")
    }


def _write_tools() -> dict[str, object]:
    allowed = set(read_only_tool_names())
    return {name: tool for name, tool in _tools().items() if name not in allowed}


def _properties(tool: object) -> dict[str, object]:
    return (tool.parameters or {}).get("properties", {})


def _goes_through_the_guard(tool: object) -> bool:
    function = tool.fn
    while function is not None:
        if getattr(function, "__rehearsable__", False):
            return True
        function = getattr(function, "__wrapped__", None)
    return False


def test_every_write_tool_can_be_rehearsed() -> None:
    missing = sorted(
        name
        for name, tool in _write_tools().items()
        if name not in NO_REHEARSAL and not {"dry_run", "validate_only"} & set(_properties(tool))
    )
    assert missing == [], f"write tools with neither dry_run nor validate_only: {missing}"


def test_the_named_exceptions_are_real_and_still_exceptions() -> None:
    writes = _write_tools()
    assert NO_REHEARSAL <= set(writes)
    for name in NO_REHEARSAL:
        assert not {"dry_run", "validate_only"} & set(_properties(writes[name])), name


def test_every_dry_run_goes_through_the_guard_or_is_a_named_older_tool() -> None:
    tools = _tools()
    with_dry_run = {name for name, tool in tools.items() if "dry_run" in _properties(tool)}
    guarded = {name for name in with_dry_run if _goes_through_the_guard(tools[name])}
    assert with_dry_run - guarded == OWN_DRY_RUN
    assert not guarded & OWN_DRY_RUN


def test_validate_only_tools_are_the_named_six() -> None:
    tools = _tools()
    assert {name for name, tool in tools.items() if "validate_only" in _properties(tool)} == VALIDATE_ONLY


def test_dry_run_is_an_optional_boolean_defaulting_to_false_everywhere() -> None:
    for name, tool in _tools().items():
        properties = _properties(tool)
        if "dry_run" not in properties:
            continue
        assert properties["dry_run"].get("type") == "boolean", name
        assert properties["dry_run"].get("default") is False, name
        assert "dry_run" not in (tool.parameters or {}).get("required", []), name


def test_the_counts_today() -> None:
    writes = _write_tools()
    tools = _tools()
    guarded = [name for name in tools if _goes_through_the_guard(tools[name])]
    assert len(writes) == 63
    assert len(guarded) == 42
    assert set(guarded) <= set(writes)
    assert len(guarded) + len(OWN_DRY_RUN) + len(VALIDATE_ONLY) + len(NO_REHEARSAL) == 63


def test_every_guarded_tool_says_so_in_its_description() -> None:
    tools = _tools()
    for name, tool in tools.items():
        if _goes_through_the_guard(tool):
            assert "dry_run " in (tool.description or ""), name


def test_feed_rule_delete_rehearsal_warns_that_meta_may_refuse_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rehearsal cannot find out that Meta has retired this delete, so it passes on what is known."""
    from dry_run_support import assert_rehearsal_is_truthful
    from meta_ads_mcp.tools import catalog_feeds

    rule = {"id": "123", "attribute": "brand", "rule_type": "mapping_rule", "params": {"map_from": "maker"}}
    check = assert_rehearsal_is_truthful(
        monkeypatch,
        catalog_feeds.delete_feed_rule,
        {"rule_id": "123"},
        {"GET 123": rule, "DELETE 123": {"success": True}},
    )
    assert check.rehearsal["warning"] == catalog_feeds.RULE_DELETE_MAY_BE_REFUSED
    assert "retired" in check.rehearsal["warning"]
    assert "warning" not in check.real_result


def test_the_change_tool_guidance_names_both_rehearsal_options() -> None:
    from dry_run_support import run_tool
    from meta_ads_mcp.tools import utility

    notes = " ".join(run_tool(utility.list_mutation_tools, {})["safety_notes"])
    assert "dry_run=true" in notes and "validate_only=true" in notes
    for name in VALIDATE_ONLY:
        assert name in notes
    assert "happens in one call" in notes


# ---- Each guarded tool is exercised, and no tool has another way to send a request. ----


def _cases() -> dict[str, tuple]:
    """One valid call per guarded tool, taken from the four per-area test files."""
    import importlib

    found: dict[str, tuple] = {}
    for area in ("execution", "campaigns_creatives", "audiences_experiments", "catalogs"):
        module = importlib.import_module(f"test_dry_run_{area}")
        for case in module.CASES:
            found.setdefault(case[0].__name__, (case[0], case[1], case[2]))
        for tool in getattr(module, "UPLOAD_TOOLS", []):
            found.setdefault(tool.__name__, (tool, module.UPLOAD_CASES[0][0], module.UPLOAD_ANSWERS))
    return found


def test_every_guarded_tool_has_a_case_that_runs_it_against_the_http_layer() -> None:
    """The marker on a tool proves nothing by itself; each guarded tool must also be run.

    The per-area files run every case in CASES for real and as a rehearsal and assert, at
    the HTTP layer, that the rehearsal sent nothing but reads. This test fails when a tool
    is guarded but has no such case.
    """
    tools = _tools()
    guarded = {name for name in tools if _goes_through_the_guard(tools[name])}
    cases = _cases()
    assert set(cases) == guarded
    # The function the cases run is the one the server has registered under that name.
    for name, (function, _arguments, _answers) in cases.items():
        assert tools[name].fn is function, name


# The only module besides graph_api.py that may name httpx, and the only things it may take
# from it: exception classes, to catch a failed read.
HTTPX_ELSEWHERE = {"tools/activity.py": {"HTTPError"}}
OTHER_WAYS_OUT = {"requests", "aiohttp", "urllib3", "socket", "ssl", "websockets", "http.client", "urllib.request", "httpcore"}
# Library names that are not ordinary words, so that even as text (a name handed to an
# importer) they are refused. "requests", "socket" and "ssl" are ordinary words and keys.
LIBRARY_NAMES_NEVER_ORDINARY_TEXT = {"httpx", "httpcore", "aiohttp", "urllib3", "websockets", "http.client", "urllib.request"}
# argument_privacy.py names the HTTP libraries' loggers, to keep argument values out of their
# logs; build_info.py names installed packages, to report their versions.
NAMES_NETWORK_LIBRARIES_AS_TEXT = {"argument_privacy.py", "build_info.py"}
# Functions that open a connection without an HTTP library. Refused by name: called, read as
# an attribute, or imported, under any alias.
RAW_CONNECTIONS = {
    "open_connection", "create_connection", "urlopen", "start_tls", "start_server",
    "connect_tcp", "open_unix_connection", "create_datagram_endpoint", "socketpair",
}
# Every module the package may import outside graph_api.py. A blocked list can only name the
# libraries someone thought of, so this is an approved list instead: a module that is not here
# fails the test until it has been checked as unable to send a request and added. None of
# these can send one, with the limits below for the four that hold something that could.
APPROVED_IMPORTS = {
    "__future__", "argparse", "ast", "asyncio", "bisect", "collections", "contextlib", "contextvars",
    "copy", "csv", "dataclasses", "datetime", "decimal", "difflib", "enum", "errno", "fcntl",
    "functools", "hashlib", "hmac", "http", "importlib", "inspect", "io", "itertools", "json",
    "logging", "math", "os", "pathlib", "re", "secrets", "stat", "subprocess", "sys", "tempfile",
    "threading", "time", "traceback", "typing", "unicodedata", "urllib", "zoneinfo",
    "meta_ads_mcp", "pydantic", "pydantic_core", "mcp", "fastmcp", "dotenv", "jsonschema", "httpx",
}
# Approved modules that hold something able to send or run a request: what may be taken from them.
ONLY_THESE_PARTS = {
    "urllib": {"urllib.parse"},
    "importlib": {"importlib.metadata", "importlib.resources"},
}
ONLY_THESE_NAMES = {"http": {"HTTPStatus"}}
ONLY_IN_THESE_FILES = {"subprocess": {"schema_audit.py"}}
# Parts of approved libraries that are clients: they exist to send requests.
CLIENT_PARTS = {
    "logging.handlers", "logging.config",
    "fastmcp.client", "fastmcp.Client",
    "mcp.client", "mcp.ClientSession",
    "asyncio.subprocess",
}


def _unapproved_imports(node: object, where: str) -> list[str]:
    """Imports of a module that is not approved, or of a part of one that is not."""
    import ast

    problems: list[str] = []
    if isinstance(node, ast.Import):
        imported = [(alias.name, None) for alias in node.names]
    elif node.level:  # a relative import stays inside the package
        return []
    else:
        imported = [(node.module or "", alias.name) for alias in node.names]
    for module, name in imported:
        root = module.split(".")[0]
        spelled = f"from {module} import {name}" if name else f"import {module}"
        if root not in APPROVED_IMPORTS:
            problems.append(f"{where}: {spelled}: {root} is not on the approved list")
            continue
        if where not in ONLY_IN_THESE_FILES.get(root, {where}):
            problems.append(f"{where}: {spelled}: {root} is approved only in {sorted(ONLY_IN_THESE_FILES[root])}")
        parts = ONLY_THESE_PARTS.get(root)
        if parts is not None:
            taken = module if module in parts or any(module.startswith(part + ".") for part in parts) else None
            if taken is None and name and f"{module}.{name}" in parts:
                taken = f"{module}.{name}"
            if taken is None:
                problems.append(f"{where}: {spelled}: only {sorted(parts)} may be taken from {root}")
        names = ONLY_THESE_NAMES.get(root)
        if names is not None and (module != root or name not in names):
            problems.append(f"{where}: {spelled}: only {sorted(names)} may be taken from {root}")
        full = f"{module}.{name}" if name else module
        if any(full == part or full.startswith(part + ".") or module == part or module.startswith(part + ".") for part in CLIENT_PARTS):
            problems.append(f"{where}: {spelled}: a client part of {root}")
    return problems


def _unapproved_by_name(name: str, where: str) -> list[str]:
    """The same rules for a module imported by a name given as text."""
    import ast

    try:
        node = ast.parse(f"import {name}").body[0]
    except SyntaxError:
        return []
    return _unapproved_imports(node, where)


def _source_problems(source: str, where: str) -> list[str]:
    """Ways a module could send a request without going through GraphAPIClient.request.

    What this is for: a new tool written the ordinary way with an HTTP library of its own
    (httpx, requests, aiohttp, urllib, a raw connection) instead of the Graph client would
    send during a rehearsal, and this test fails for it. It reads imports (at any level,
    under any alias, or by a name given as text), every use of the httpx name, and the
    connection functions.

    What it is not: a proof that no code can send. Python has more ways to reach the
    network than a reading of source can list, inside approved libraries too. The guarantee
    that a rehearsal sends nothing comes from the per-tool tests, which run every guarded
    tool against the HTTP layer; this check only catches the ordinary mistake early.
    """
    import ast

    tree = ast.parse(source)
    allowed = HTTPX_ELSEWHERE.get(where, set())
    problems: list[str] = []
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            problems += _unapproved_imports(node, where)
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if alias.name in OTHER_WAYS_OUT or root in OTHER_WAYS_OUT:
                    problems.append(f"{where}: import {alias.name}")
                if root == "httpx":
                    if where not in HTTPX_ELSEWHERE or alias.name != "httpx":
                        problems.append(f"{where}: import {alias.name}")
                    aliases.add(alias.asname or root)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module in OTHER_WAYS_OUT or module.split(".")[0] in OTHER_WAYS_OUT:
                problems.append(f"{where}: from {module} import ...")
            for alias in node.names:
                if f"{module}.{alias.name}" in OTHER_WAYS_OUT:
                    problems.append(f"{where}: from {module} import {alias.name}")
            if module.split(".")[0] == "httpx":
                problems += [
                    f"{where}: from {module} import {alias.name}"
                    for alias in node.names
                    if module != "httpx" or alias.name not in allowed
                ]
        elif isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            given = list(node.args) + [keyword.value for keyword in node.keywords]
            named = [arg.value for arg in given if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
            if called in {"import_module", "__import__"} and any(
                name.split(".")[0] in OTHER_WAYS_OUT | {"httpx"} or name in OTHER_WAYS_OUT for name in named
            ):
                problems.append(f"{where}: {called}({named[0]!r})")
            if called in {"import_module", "__import__"}:
                for name in named:
                    problems += _unapproved_by_name(name, where)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and (
            (node.value.id, node.attr) in {("urllib", "request"), ("http", "client")}
        ):
            problems.append(f"{where}: line {node.lineno} uses {node.value.id}.{node.attr}")
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str)
            and where not in NAMES_NETWORK_LIBRARIES_AS_TEXT
            and any(
                node.value.strip() == name or node.value.strip().startswith(name + ".")
                for name in LIBRARY_NAMES_NEVER_ORDINARY_TEXT
            )
        ):
            # However it is then imported, a tool has no reason to spell one of these names.
            problems.append(f"{where}: line {node.lineno} names {node.value.strip()!r}")
        elif isinstance(node, ast.Subscript):
            target = node.value
            is_sys_modules = (
                isinstance(target, ast.Attribute) and target.attr == "modules"
                and isinstance(target.value, ast.Name) and target.value.id == "sys"
            )
            key = node.slice.value if isinstance(node.slice, ast.Constant) else None
            if is_sys_modules and isinstance(key, str) and key.split(".")[0] in OTHER_WAYS_OUT | {"httpx"}:
                problems.append(f"{where}: sys.modules[{key!r}]")
    for node in ast.walk(tree):
        named = (
            node.attr if isinstance(node, ast.Attribute)
            else node.id if isinstance(node, ast.Name)
            else None
        )
        if named in RAW_CONNECTIONS:
            problems.append(f"{where}: line {node.lineno} uses {named}")
        if isinstance(node, ast.ImportFrom):
            problems += [
                f"{where}: line {node.lineno} imports {alias.name}"
                for alias in node.names if alias.name in RAW_CONNECTIONS
            ]
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.strip() in RAW_CONNECTIONS:
            problems.append(f"{where}: line {node.lineno} names {node.value.strip()!r}")
    # Every use of the httpx name must be `<name>.<allowed exception class>`; anything else
    # (a client, a transport, getattr on the module, passing the module on) is refused.
    permitted_uses = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
        and node.value.id in aliases and node.attr in allowed
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in aliases and id(node) not in permitted_uses:
            problems.append(f"{where}: line {node.lineno} uses {node.id} for something other than {sorted(allowed)}")
    return problems


def test_only_the_graph_client_can_send_a_request() -> None:
    """A rehearsal is enforced in GraphAPIClient.request, so nothing else may send.

    No module but graph_api.py may build an HTTP client or import another way to reach
    the network, and graph_api.py hands requests to httpx in exactly one place.
    """
    import ast
    from pathlib import Path

    import meta_ads_mcp

    package = Path(meta_ads_mcp.__file__).parent
    problems: list[str] = []
    for path in sorted(package.rglob("*.py")):
        where = path.relative_to(package).as_posix()
        if where != "graph_api.py":
            problems += _source_problems(path.read_text(encoding="utf-8"), where)
    assert problems == []

    graph_api = (package / "graph_api.py").read_text(encoding="utf-8")
    handed_over = [
        node
        for node in ast.walk(ast.parse(graph_api))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"request", "send", "stream", "post", "put", "patch", "delete"}
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id != "self"
    ]
    assert [(node.func.value.id, node.func.attr) for node in handed_over] == [("client", "request")]


@pytest.mark.parametrize(
    "body",
    [
        "import httpx\nasync def f():\n    async with httpx.AsyncClient() as c:\n        await c.delete('https://example.invalid')\n",
        "async def f():\n    import httpx as transport\n    async with getattr(transport, 'AsyncClient')() as c:\n        await c.request('DELETE', 'https://example.invalid')\n",
        "from httpx import AsyncClient\n",
        "from httpx import HTTPError\n",
        "import httpx as h\nclient = h\n",
        "import importlib\nh = importlib.import_module('httpx')\n",
        "import importlib\nh = importlib.import_module(name='httpx')\n",
        "from importlib import import_module as load\nh = load('httpx')\n",
        "h = __import__(name='httpx')\n",
        "import urllib\nurllib.request.urlopen('https://example.invalid')\n",
        "import http\nc = http.client.HTTPSConnection('example.invalid')\n",
        "import asyncio\nasync def f():\n    await asyncio.open_connection('example.invalid', 443, ssl=True)\n",
        "NAME = 'httpx'\n",
        "async def f():\n    import anyio\n    await anyio.connect_tcp('example.invalid', 443, tls=True)\n",
        "from asyncio import open_connection as connect\n",
        "import asyncio\nconnect = asyncio.open_connection\n",
        "import asyncio\nconnect = getattr(asyncio, 'open_connection')\n",
        "import trio\n",
        "import smtplib\n",
        "import ftplib\n",
        "import xmlrpc.client\n",
        "import urllib\n",
        "from urllib import request\n",
        "from urllib import parse, request\n",
        "import http\n",
        "from http import client\n",
        "from http import server\n",
        "import importlib\n",
        "from importlib import import_module\n",
        "import subprocess\n",
        "import some_new_library\n",
        "from logging.handlers import HTTPHandler\n",
        "import logging.handlers\n",
        "from logging import handlers\n",
        "from fastmcp import Client\n",
        "from fastmcp.client import Client\n",
        "from mcp import ClientSession\n",
        "from mcp.client.streamable_http import streamable_http_client\n",
        "x = __import__('xmlrpc.client', fromlist=['ServerProxy'])\n",
        "import importlib.metadata\nx = importlib.metadata.import_module('smtplib')\n",
        "h = __import__('httpx')\n",
        "import sys\nh = sys.modules['httpx']\n",
        "import requests\n",
        "import urllib.request\n",
        "from urllib import request\n",
        "import http.client\n",
        "import socket\n",
        "import aiohttp\n",
    ],
)
def test_the_source_check_catches_each_way_of_sending_it_knows(body: str) -> None:
    assert _source_problems(body, "tools/example.py") != []


def test_the_source_check_allows_what_is_there_today() -> None:
    allowed = "import httpx\ntry:\n    pass\nexcept (ValueError, httpx.HTTPError):\n    pass\n"
    assert _source_problems(allowed, "tools/activity.py") == []
    # The same code in a module that is not on the list is refused.
    assert _source_problems(allowed, "tools/example.py") != []
    assert _source_problems("import asyncio\nimport json\n", "tools/example.py") == []
    for body in (
        "from urllib.parse import urlsplit\n",
        "import urllib.parse\n",
        "from urllib import parse\n",
        "from http import HTTPStatus\n",
        "from importlib.metadata import version\n",
        "from importlib.resources import files\n",
        "from . import schemas\nfrom .errors import ValidationError\n",
        "from meta_ads_mcp.errors import ValidationError\n",
    ):
        assert _source_problems(body, "tools/example.py") == [], body
    assert _source_problems("import subprocess\n", "schema_audit.py") == []


def test_the_approved_import_list_holds_nothing_unused() -> None:
    """A name left on the list after its last import is gone would approve it for the future unseen."""
    import ast
    from pathlib import Path

    import meta_ads_mcp

    package = Path(meta_ads_mcp.__file__).parent
    used: set[str] = set()
    for path in package.rglob("*.py"):
        if path.name == "graph_api.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                used |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                used.add(node.module.split(".")[0])
    assert APPROVED_IMPORTS == used


# ---- dry_run or validate_only inside params is refused, never sent on as a field. ----


def _with_params(arguments: dict, extra: dict) -> dict:
    merged = dict(arguments)
    merged["params"] = {**(arguments.get("params") or {}), **extra}
    return merged


def _tools_with_graph_params() -> list[str]:
    tools = _tools()
    return sorted(
        name
        for name in _cases()
        if "params" in _properties(tools[name]) and name != "create_feed_rule"
    )


@pytest.mark.parametrize("name", _tools_with_graph_params())
@pytest.mark.parametrize("key", ["dry_run", "validate_only", " Dry_Run "])
@pytest.mark.parametrize("own_dry_run", [None, False, True])
def test_a_rehearsal_option_inside_params_is_refused_and_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch, name: str, key: str, own_dry_run: bool | None
) -> None:
    from dry_run_support import CannedGraph, run_tool
    from meta_ads_mcp.errors import ValidationError

    tool, arguments, answers = _cases()[name]
    called = _with_params(arguments, {key: True})
    if own_dry_run is not None:
        called["dry_run"] = own_dry_run
    graph = CannedGraph(monkeypatch, answers)
    with pytest.raises(ValidationError, match="option of the tool|options of the tool"):
        run_tool(tool, called)
    assert graph.http == [], "nothing may be read or sent before the refusal"


def test_the_tools_checked_for_params_are_the_ones_expected() -> None:
    assert len(_tools_with_graph_params()) >= 10
    assert "create_custom_audience" in _tools_with_graph_params()


def test_the_shared_params_merge_refuses_a_rehearsal_option() -> None:
    from meta_ads_mcp.errors import ValidationError
    from meta_ads_mcp.graph_payload import merge_graph_payload

    for key in ("dry_run", "validate_only", "DRY_RUN"):
        with pytest.raises(ValidationError, match="option of the tool"):
            merge_graph_payload({"name": "x"}, {key: True})
    assert merge_graph_payload({"name": "x"}, {"description": "y"}) == {"name": "x", "description": "y"}


def test_a_feed_rule_may_use_dry_run_as_one_of_its_own_data_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """create_feed_rule's params is a map of the caller's own values, so the key is data there."""
    from dry_run_support import CannedGraph, run_tool

    tool, arguments, answers = _cases()["create_feed_rule"]
    graph = CannedGraph(monkeypatch, answers)
    result = run_tool(tool, {**_with_params(arguments, {"dry_run": "x"}), "dry_run": True})
    graph.assert_nothing_left()
    assert result["dry_run"] is True and "dry_run" in str(result["would_send"]["data"])


def test_the_exact_call_from_the_review_is_refused_through_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import json

    from dry_run_support import CannedGraph

    graph = CannedGraph(monkeypatch, {"POST act_123/customaudiences": {"id": "456"}})
    monkeypatch.setenv("META_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("META_READ_ONLY", "false")

    async def call() -> None:
        await mcp_server.call_tool("call_tool", {
            "tool_name": "create_custom_audience",
            "arguments": json.dumps({
                "account_id": "123", "name": "QA preview", "customer_file_source": "USER_PROVIDED_ONLY",
                "params": {"dry_run": True},
            }),
        })

    with pytest.raises(Exception, match="options of the tool"):
        asyncio.run(call())
    assert graph.http == []


@pytest.mark.parametrize("name", ["delete_ad", "delete_adset", "delete_campaign", "delete_creative", "delete_audience"])
def test_a_delete_rehearsal_refuses_an_answer_about_another_object(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """A person approves the delete on the name shown, so it must be the name of the object asked about."""
    from dry_run_support import CannedGraph, run_tool
    from meta_ads_mcp.errors import MetaApiError

    tool, arguments, _answers = _cases()[name]
    graph = CannedGraph(monkeypatch, {"GET 123": {"id": "999", "name": "Another"}})
    with pytest.raises(MetaApiError, match="about a different object"):
        run_tool(tool, {**arguments, "dry_run": True})
    graph.assert_nothing_left()


# ---- An authentication field a caller put in params is not shown back. ----


@pytest.mark.parametrize("field", ["appsecret_proof", "client_secret"])
def test_a_rehearsal_hides_an_authentication_field_the_caller_supplied(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    from dry_run_support import CannedGraph, run_tool
    from meta_ads_mcp.tools import audiences

    secret = "ab" * 32
    arguments = {
        "account_id": "123", "name": "QA preview", "customer_file_source": "USER_PROVIDED_ONLY",
        "params": {field: secret, "nested": {field: secret, "list": [{field: secret}]}},
    }
    real = CannedGraph(monkeypatch, {"POST act_123/customaudiences": {"id": "456"}})
    run_tool(audiences.create_custom_audience, arguments)
    assert real.change_calls()[0].data[field] == secret, "the real request still carries it"

    rehearsed = CannedGraph(monkeypatch, {})
    result = run_tool(audiences.create_custom_audience, {**arguments, "dry_run": True})
    rehearsed.assert_nothing_left()
    assert result["would_send"]["data"][field] == "[redacted]"
    assert result["would_send"]["data"]["name"] == "QA preview"
    # Deeper down the same name is the caller's data, not a field Meta authenticates with.
    assert result["would_send"]["data"]["nested"] == {field: secret, "list": [{field: secret}]}


def test_a_feed_rule_mapping_whose_values_are_named_like_authentication_fields_is_shown_as_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dry_run_support import CannedGraph, run_tool, would_send_of
    from meta_ads_mcp.tools import catalog_feeds

    mapping = {"access_token": "mapped-access", "appsecret_proof": "mapped-proof", "client_secret": "mapped-client"}
    arguments = {"feed_id": "101", "attribute": "brand", "rule_type": "value_mapping_rule", "params": mapping}
    real = CannedGraph(monkeypatch, {"POST 101/rules": {"id": "303"}})
    run_tool(catalog_feeds.create_feed_rule, arguments)
    sent = would_send_of(real.change_calls()[0])

    rehearsed = CannedGraph(monkeypatch, {})
    result = run_tool(catalog_feeds.create_feed_rule, {**arguments, "dry_run": True})
    rehearsed.assert_nothing_left()
    assert result["would_send"] == sent
    assert result["would_send"]["data"]["params"] == mapping


# ---- Text is shown as it would be sent; only a request's own authentication fields are hidden. ----


@pytest.mark.parametrize(
    "address",
    [
        "https://assets.example.invalid/hero.png?access_token=VALUE&format=png",
        "https://assets.example.invalid/hero.png?X-Amz-Signature=VALUE&X-Amz-Expires=600",
        "https://p.example.invalid/i?url=https%3A%2F%2Fa.example.invalid%2Fh.png%3Faccess_token%3DVALUE",
    ],
)
def test_a_rehearsal_shows_an_image_address_whole_as_it_would_be_sent(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    """A web address is the caller's own argument; a rehearsal shows it as sent, query included."""
    from dry_run_support import CannedGraph, run_tool, would_send_of
    from meta_ads_mcp.tools import creatives

    arguments = {"account_id": "123", "image_url": address, "name": "Hero"}
    answer = {"images": {"hero.png": {"hash": "abc", "url": "https://cdn.example.invalid/h.png"}}}
    real = CannedGraph(monkeypatch, {"POST act_123/adimages": answer})
    run_tool(creatives.upload_creative_asset, arguments)
    rehearsed = CannedGraph(monkeypatch, {})
    result = run_tool(creatives.upload_creative_asset, {**arguments, "dry_run": True})
    rehearsed.assert_nothing_left()
    assert result["would_send"] == would_send_of(real.change_calls()[0])
    assert result["would_send"]["data"]["url"] == address


def test_a_rehearsal_shows_ad_copy_exactly_as_it_would_be_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    from dry_run_support import CannedGraph, run_tool, would_send_of
    from meta_ads_mcp.tools import creatives

    message = "Learn OAuth. Our starter template uses access_token={{ACCESS_TOKEN}} as a placeholder."
    arguments = {
        "account_id": "123", "name": "OAuth guide",
        "object_story_spec": {"page_id": "101", "link_data": {"link": "https://docs.example.invalid/oauth", "message": message}},
    }
    real = CannedGraph(monkeypatch, {"POST act_123/adcreatives": {"id": "456"}})
    run_tool(creatives.create_ad_creative, arguments)
    rehearsed = CannedGraph(monkeypatch, {})
    result = run_tool(creatives.create_ad_creative, {**arguments, "dry_run": True})
    rehearsed.assert_nothing_left()
    assert result["would_send"] == would_send_of(real.change_calls()[0])
    assert message in str(result["would_send"]["data"])


def test_a_feed_rule_address_with_a_login_keeps_its_password_hidden_in_a_rehearsal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The feed tools' own masking hides the whole password, whatever text the password holds."""
    from dry_run_support import CannedGraph, run_tool
    from meta_ads_mcp.tools import catalog_feeds

    address = "https://merchant:PRIVATEPREFIX-access_token=remaining@assets.example.invalid/fallback.jpg"
    rehearsed = CannedGraph(monkeypatch, {})
    result = run_tool(catalog_feeds.create_feed_rule, {
        "feed_id": "101", "attribute": "image_link", "rule_type": "fallback_rule",
        "params": {"user_default_value": address}, "dry_run": True,
    })
    rehearsed.assert_nothing_left()
    assert "PRIVATEPREFIX" not in str(result) and "remaining" not in str(result)
    assert "https://merchant:[redacted]@assets.example.invalid/fallback.jpg" in str(result)


def test_only_a_requests_own_authentication_fields_are_hidden() -> None:
    from meta_ads_mcp import rehearsal

    fields = {
        "access_token": "SECRET", " AppSecret_Proof ": "SECRET", "client_secret": "SECRET",
        "name": "access_token=shown-as-sent",
        "spec": {"access_token": "caller data, shown", "link": "https://x.example.invalid/?access_token=shown"},
    }
    shown = rehearsal._without_auth_fields(fields)
    assert shown == {
        "access_token": "[redacted]", " AppSecret_Proof ": "[redacted]", "client_secret": "[redacted]",
        "name": fields["name"], "spec": fields["spec"],
    }
