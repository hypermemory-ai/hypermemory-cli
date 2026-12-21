"""Contract parity: the CLI must reach every REST-backed memory tool and every
input property of the memory API contract, and must only call routes the
server serves. Both contract files belong to the server: maintainers name them in
HM_MEMORY_CONTRACT and HM_ROUTE_OWNERSHIP, and without them this module is skipped.

Each tool below lists CLI invocations that together set every input
property. The test runs them against a mocked server, captures the HTTP
requests, and checks that

- the request goes to a live memory REST route owned by that tool,
- the union of sent argument names equals the tool's schema properties
  (nothing missing, nothing outside the schema).

A tool added to the contract without a CLI path fails
``test_every_rest_tool_has_a_cli_path``. Exclusions are explicit and
documented in ``MCP_ONLY_TOOLS`` / ``ROUTE_EXCLUSIONS``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx

from cli_tests.conftest import load_contract, make_runner
from hypermemory_cli.config import Config
from hypermemory_cli.main import app

API = "https://api.example.com"

# Tools with no REST route: reachable over MCP only, so the CLI cannot offer them.
MCP_ONLY_TOOLS = {
    "hm_get_chat_context": "MCP-only: the server has no /api/v1/memory route for it.",
}

# Contract REST routes the CLI deliberately does not call, with the reason.
ROUTE_EXCLUSIONS = {
    ("GET", "/api/v1/memory/skills"): "hm_skill's GET form; the CLI uses POST /skills, which takes the same arguments.",
    ("GET", "/api/v1/memory/export"): (
        "Retired synchronous export (410 export_moved); hm export uses the asynchronous "
        "POST /exports → GET /exports/{id} → GET /exports/{id}/download flow."
    ),
}

runner = make_runner()


CONTRACT = load_contract("HM_MEMORY_CONTRACT")
OWNERSHIP = load_contract("HM_ROUTE_OWNERSHIP")
TOOLS = {tool["name"]: tool for tool in CONTRACT["mcp"]["tools"]}


def _ownership_rows() -> list[dict]:
    rows: list[dict] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("handler"), str) and node["handler"].startswith("memory_rest::"):
                rows.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(OWNERSHIP)
    return rows


LIVE_ROUTES = [row for row in _ownership_rows() if row.get("status") == "live"]


def _pattern(path: str) -> re.Pattern[str]:
    regex = re.sub(r"\{[a-z_]+(:path)?\}", lambda m: ".+" if m.group(1) else "[^/]+", path)
    return re.compile(f"^{regex}$")


def _live_route(method: str, path: str) -> dict | None:
    for row in LIVE_ROUTES:
        if row["method"] == method and _pattern(row["path"]).match(path):
            return row
    return None


def _sample(schema: dict) -> Any:
    kinds = [schema.get("type")] + [s.get("type") for s in schema.get("anyOf", [])]
    if "enum" in schema:
        return schema["enum"][0]
    if "integer" in kinds:
        return max(1, schema.get("minimum", 1))
    if "boolean" in kinds:
        return True
    if "array" in kinds:
        return [{"category": "coding", "weight": 100}]
    if "object" in kinds:
        return {"k": "v"}
    return "x"


def _token_report() -> dict:
    props = TOOLS["hm_tokens"]["input_schema"]["properties"]
    return {name: _sample(schema) for name, schema in props.items()}


def _invocations(tmp_path: Path) -> dict[str, list[list[str]]]:
    upload = tmp_path / "notes.txt"
    upload.write_text("hello")
    return {
        "hm_get_overview": [["overview"], ["overview", "--org", "org_1"]],
        "hm_recall": [
            ["recall", "q", "--max-results", "5", "--force-regex", "--session-id", "s1"],
            ["recall", "q", "--org", "org_1"],
        ],
        "hm_store": [
            [
                "store",
                "fact_a",
                "desc",
                "--type",
                "fact",
                "--data",
                '{"a":1}',
                "--rels",
                '[{"to_key":"b","relationship":"r"}]',
                "--asset",
                "file_1",
                "--search-text",
                "st",
                "--session-id",
                "s1",
                "--if-exists",
                "keep",
            ]
        ],
        "hm_update": [
            [
                "update",
                "fact_a",
                "--desc",
                "d",
                "--type",
                "fact",
                "--data",
                '{"a":2}',
                "--asset",
                "f",
                "--search-text",
                "s",
            ],
            ["update", "--edge-id", "e1", "--edge-version", "3", "--desc", "d"],
        ],
        "hm_forget": [["forget", "fact_a"], ["forget", "--edge-id", "e1", "--edge-version", "2"]],
        "hm_add_relationships": [["relate", "--from", "a", "--to", "b", "--rel", "a feeds b"]],
        "hm_find_related": [
            [
                "find",
                "a",
                "--depth",
                "2",
                "--query",
                "q",
                "--max",
                "10",
                "--relationship-pattern",
                "uses",
                "--lens",
                "org",
                "--session-id",
                "s1",
                "--org",
                "org_1",
            ]
        ],
        "hm_get_nodes": [
            [
                "nodes",
                "a",
                "--no-relationships",
                "--no-duplicates",
                "--relationship-detail",
                "full",
                "--participant-limit",
                "50",
                "--enrichment-history",
                "--session-relationships",
                "--org",
                "org_1",
            ]
        ],
        "hm_ingest": [["ingest", "text", "--context", "ctx"]],
        "hm_list_orphans": [["orphans", "--limit", "5", "--cursor", "c1", "--org", "org_1"]],
        "hm_list_files": [["files", "--type", "document", "--search", "s", "--limit", "5"]],
        "hm_upload_file": [["upload", str(upload), "--desc", "d", "--key", "file_notes"]],
        "hm_timeline": [
            ["timeline", "--query", "q", "--node", "a", "--period", "24h", "--start", "s", "--end", "e", "--limit", "5"]
        ],
        "hm_timeline_write": [
            [
                "timeline-write",
                "summary",
                "--meta",
                '{"k":"v"}',
                "--usage",
                '{"ai_tool":"t"}',
                "--segments",
                '[{"category":"coding","weight":100}]',
            ]
        ],
        "hm_tokens": [["hm_tokens", json.dumps(_token_report())]],
        "hm_skill": [
            ["skill", "list", "--name", "n", "--content"],
            ["skill", "get", "--variant", "general", "--skill-id", "sk1", "--no-content"],
            ["skill", "check", "--current-version", "0.1.0", "--content"],
        ],
        "hm_tabular": [
            ["tabular", "outline", "f1", "--no-regions", "--max-sheets", "5"],
            ["tabular", "range", "f1", "--sheet", "S", "--range", "A1:B2", "--max-cells", "4"],
            ["tabular", "search", "f1", "rev", "--sheet", "S", "--limit", "5"],
            [
                "tabular",
                "trace",
                "f1",
                "--sheet",
                "S",
                "--cell",
                "B2",
                "--direction",
                "dependents",
                "--max-depth",
                "2",
                "--max-nodes",
                "9",
            ],
        ],
    }


# Non-tool memory REST routes and the CLI commands that call them.
NON_TOOL_INVOCATIONS = [["health"], ["ready"], ["relationships", "fact/with space"]]


def test_relationship_keys_are_sent_as_one_path_segment():
    (request,) = _run(["relationships", "fact/with space"])
    assert _path(request) == "/api/v1/memory/relationships/fact%2Fwith%20space"
    assert request.url.query == b""


def _run(argv: list[str]) -> list[httpx.Request]:
    """Run one CLI invocation against a mocked server; return its requests."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    with (
        patch("hypermemory_cli.main.load_config", return_value=Config(api_key="hm_test", api_url=API)),
        respx.mock(assert_all_called=False) as mock,
    ):
        mock.route(host="api.example.com").mock(side_effect=respond)
        result = runner.invoke(app, argv)
    assert result.exit_code == 0, f"hm {' '.join(argv)} failed: {result.output}"
    assert requests, f"hm {' '.join(argv)} sent no request"
    return requests


def _path(request: httpx.Request) -> str:
    """The request path as sent: percent-encoding kept, query dropped."""
    return request.url.raw_path.decode("ascii").split("?", 1)[0]


def _arguments(request: httpx.Request) -> set[str]:
    if request.method == "GET":
        return set(request.url.params.keys())
    body = json.loads(request.content or b"{}")
    assert isinstance(body, dict)
    return set(body)


def test_contract_files_are_the_server_contracts():
    assert CONTRACT["contract_version"] == 1
    assert TOOLS, "contract has no tools"
    assert LIVE_ROUTES, "route ownership has no live memory REST routes"


def test_every_rest_tool_has_a_cli_path(tmp_path):
    rest_tools = set(TOOLS) - set(MCP_ONLY_TOOLS)
    covered = set(_invocations(tmp_path))
    assert rest_tools - covered == set(), f"contract tools without a CLI command: {sorted(rest_tools - covered)}"
    assert covered - rest_tools == set(), f"parity table names unknown tools: {sorted(covered - rest_tools)}"


def test_mcp_only_exclusions_really_have_no_rest_route():
    for tool in MCP_ONLY_TOOLS:
        assert tool in TOOLS, f"stale exclusion: {tool} is not in the contract"
        assert not [row for row in LIVE_ROUTES if row.get("tool") == tool], f"{tool} now has a REST route"


@pytest.mark.parametrize("tool", sorted(set(TOOLS) - set(MCP_ONLY_TOOLS)))
def test_every_input_property_has_a_cli_path(tool, tmp_path):
    expected = set(TOOLS[tool]["input_schema"].get("properties", {}))
    sent: set[str] = set()
    for argv in _invocations(tmp_path)[tool]:
        for request in _run(argv):
            route = _live_route(request.method, _path(request))
            assert route is not None, f"hm {argv[0]} called an unserved route {request.method} {_path(request)}"
            assert route.get("tool") == tool, f"hm {argv[0]} reached {route['id']}, not a {tool} route"
            sent |= _arguments(request)
    assert expected - sent == set(), f"{tool}: properties with no CLI option: {sorted(expected - sent)}"
    assert sent - expected == set(), f"{tool}: CLI sends properties outside the contract: {sorted(sent - expected)}"


def test_tabular_subcommands_send_the_mode_of_their_route(tmp_path):
    for argv in _invocations(tmp_path)["hm_tabular"]:
        (request,) = _run(argv)
        assert request.url.path == f"/api/v1/memory/tabular/{argv[1]}"
        assert json.loads(request.content)["mode"] == argv[1]


def test_every_contract_rest_route_is_covered(tmp_path):
    observed: set[tuple[str, str]] = set()
    argvs = [argv for runs in _invocations(tmp_path).values() for argv in runs] + NON_TOOL_INVOCATIONS
    for argv in argvs:
        for request in _run(argv):
            assert _live_route(request.method, _path(request)), f"unserved: {request.method} {_path(request)}"
            observed.add((request.method, _path(request)))
    missing = []
    for route in CONTRACT["rest"]["memory_routes"]:
        for method in route["methods"]:
            if method == "HEAD" or (method, route["path"]) in ROUTE_EXCLUSIONS:
                continue
            pattern = _pattern(route["path"])
            if not any(m == method and pattern.match(p) for m, p in observed):
                missing.append(f"{method} {route['path']}")
    assert missing == [], f"contract REST routes with no CLI command: {missing}"


def test_route_exclusions_are_true():
    contract_routes = {
        (method, route["path"]) for route in CONTRACT["rest"]["memory_routes"] for method in route["methods"]
    }
    for key in ROUTE_EXCLUSIONS:
        assert key in contract_routes, f"stale route exclusion: {key}"
    # The synchronous export is not a live route; its asynchronous replacement is.
    assert _live_route("GET", "/api/v1/memory/export") is None
    assert _live_route("POST", "/api/v1/memory/exports")
    assert _live_route("GET", "/api/v1/memory/exports/ex1")
    assert _live_route("GET", "/api/v1/memory/exports/ex1/download")
    assert _live_route("POST", "/api/v1/memory/skills")


def test_export_command_only_calls_live_routes():
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if request.method == "POST":
            return httpx.Response(202, json={"export_id": "ex1", "status": "queued", "status_url": "/x"})
        if path.endswith("/download"):
            return httpx.Response(200, content=b"{}")
        return httpx.Response(
            200,
            json={
                "export_id": "ex1",
                "status": "published",
                "download_url": "/api/v1/memory/exports/ex1/download?token=t",
            },
        )

    with (
        patch("hypermemory_cli.main.load_config", return_value=Config(api_key="hm_test", api_url=API)),
        respx.mock(assert_all_called=False) as mock,
    ):
        mock.route(host="api.example.com").mock(side_effect=respond)
        result = runner.invoke(app, ["export"])
    assert result.exit_code == 0, result.output
    assert calls == [
        ("POST", "/api/v1/memory/exports"),
        ("GET", "/api/v1/memory/exports/ex1"),
        ("GET", "/api/v1/memory/exports/ex1/download"),
    ]
    for method, path in calls:
        assert _live_route(method, path), f"unserved: {method} {path}"
