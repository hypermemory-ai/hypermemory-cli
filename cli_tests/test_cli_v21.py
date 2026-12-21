"""2.1.0 behaviour: request bodies of the new options, --json output and
errors, exit codes, hm tabular, the asynchronous hm export, and
hm login --api-key. HTTP is mocked with respx."""

from __future__ import annotations

import hashlib
import json
from unittest.mock import patch

import httpx
import pytest
import respx

from cli_tests.conftest import make_runner
from hypermemory_cli import __version__
from hypermemory_cli.config import Config, _load_config_file, load_config
from hypermemory_cli.errors import ExitCode
from hypermemory_cli.main import app

API = "https://api.example.com"
BASE = f"{API}/api/v1/memory"
runner = make_runner()


@pytest.fixture
def cfg():
    with patch("hypermemory_cli.main.load_config", return_value=Config(api_key="hm_test", api_url=API)):
        yield


def _body(route: respx.Route) -> dict:
    return json.loads(route.calls.last.request.content)


# ── Request bodies ─────────────────────────────────────────────


@respx.mock
def test_recall_sends_only_given_options(cfg):
    route = respx.post(f"{BASE}/recall").respond(json={"results": []})
    assert runner.invoke(app, ["recall", "auth"]).exit_code == 0
    assert _body(route) == {"query": "auth"}
    assert runner.invoke(app, ["recall", "^dec", "-n", "3", "--force-regex", "--session-id", "s9"]).exit_code == 0
    assert _body(route) == {"query": "^dec", "max_results": 3, "force_regex": True, "session_id": "s9"}


@respx.mock
def test_store_with_assets_search_text_and_session(cfg):
    route = respx.post(f"{BASE}/store").respond(json={"status": "created"})
    result = runner.invoke(
        app,
        [
            "store",
            "artifact_x",
            "Spec",
            "-a",
            "file_1",
            "-a",
            "https://e.x/a",
            "--search-text",
            "spec q3",
            "--session-id",
            "s1",
        ],
    )
    assert result.exit_code == 0, result.output
    assert _body(route) == {
        "key": "artifact_x",
        "description": "Spec",
        "assets": ["file_1", "https://e.x/a"],
        "search_text": "spec q3",
        "session_id": "s1",
    }


@respx.mock
def test_store_invalid_data_json_is_a_usage_error(cfg):
    route = respx.post(f"{BASE}/store").respond(json={})
    result = runner.invoke(app, ["store", "k", "d", "--data", "{oops"])
    assert result.exit_code == ExitCode.USAGE
    assert not route.called
    result = runner.invoke(app, ["store", "k", "d", "--data", "[1]"])
    assert result.exit_code == ExitCode.USAGE


@respx.mock
def test_update_edge_by_id_and_version(cfg):
    route = respx.post(f"{BASE}/update").respond(json={"status": "updated"})
    result = runner.invoke(app, ["update", "--edge-id", "e1", "--edge-version", "4", "--desc", "new label"])
    assert result.exit_code == 0, result.output
    assert _body(route) == {"edge_id": "e1", "edge_version": 4, "description": "new label"}


@pytest.mark.parametrize(
    "argv",
    [
        ["update", "--desc", "x"],
        ["update", "k", "--edge-id", "e1"],
        ["update", "k", "--edge-version", "1"],
        ["forget"],
        ["forget", "k", "--edge-id", "e1"],
        ["forget", "k", "--edge-version", "1"],
    ],
)
@respx.mock
def test_node_or_edge_target_is_validated_before_any_request(cfg, argv):
    route = respx.route(host="api.example.com").respond(json={})
    result = runner.invoke(app, argv)
    assert result.exit_code == ExitCode.USAGE
    assert not route.called


@respx.mock
def test_forget_edge_and_202_deleting(cfg):
    route = respx.post(f"{BASE}/forget").respond(202, json={"status": "deleting", "key": "k"})
    result = runner.invoke(app, ["forget", "k"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["status"] == "deleting"
    runner.invoke(app, ["forget", "--edge-id", "e2"])
    assert _body(route) == {"edge_id": "e2"}


@respx.mock
def test_nodes_new_options(cfg):
    route = respx.post(f"{BASE}/nodes").respond(json={"nodes": {}})
    result = runner.invoke(
        app,
        ["nodes", "a", "--relationship-detail", "full", "--participant-limit", "0", "--no-enrichment-history"],
    )
    assert result.exit_code == 0, result.output
    assert _body(route) == {
        "keys": ["a"],
        "include_relationships": True,
        "include_duplicates": True,
        "relationship_detail": "full",
        "participant_limit": 0,
        "include_enrichment_history": False,
    }
    assert runner.invoke(app, ["nodes", "a", "--relationship-detail", "everything"]).exit_code == ExitCode.USAGE
    assert runner.invoke(app, ["nodes", "a", "--participant-limit", "101"]).exit_code == ExitCode.USAGE


@respx.mock
def test_find_session_and_relationship_pattern_alias(cfg):
    route = respx.post(f"{BASE}/find-related").respond(json={"results": []})
    assert runner.invoke(app, ["find", "a", "--rel", "uses", "--session-id", "s1"]).exit_code == 0
    assert _body(route) == {"start_node": "a", "max_nodes": 50, "relationship_pattern": "uses", "session_id": "s1"}


@respx.mock
def test_timeline_write_meta(cfg, tmp_path):
    route = respx.post(f"{BASE}/timeline/write").respond(json={"status": "ok"})
    meta = tmp_path / "meta.json"
    meta.write_text('{"release": "2.1.0"}')
    assert runner.invoke(app, ["timeline-write", "shipped", "--meta", f"@{meta}"]).exit_code == 0
    assert _body(route) == {"summary": "shipped", "meta": {"release": "2.1.0"}}


@respx.mock
def test_relate_batch_with_hyperedge(cfg):
    route = respx.post(f"{BASE}/relationships").respond(json={"created": 2})
    rels = [
        {"from_key": "a", "to_key": "b", "relationship": "a feeds b"},
        {"participant_keys": ["a", "b", "c"], "relationship": "board", "description": "d" * 80},
    ]
    assert runner.invoke(app, ["relate", "--rels", json.dumps(rels)]).exit_code == 0
    assert _body(route) == {"relationships": rels}
    assert runner.invoke(app, ["relate", "--from", "a"]).exit_code == ExitCode.USAGE
    assert runner.invoke(app, ["relate", "--rels", "[]", "--from", "a"]).exit_code == ExitCode.USAGE


@respx.mock
def test_skill_get_by_name_does_not_force_a_variant(cfg):
    route = respx.post(f"{BASE}/skills").respond(json={"skill": {"name": "my-skill"}})
    assert runner.invoke(app, ["skill", "get", "--name", "my-skill"]).exit_code == 0
    assert _body(route) == {"action": "get", "include_content": True, "name": "my-skill"}
    assert runner.invoke(app, ["skill", "check", "--current-version", "1", "--skill-id", "sk"]).exit_code == 0
    assert _body(route) == {"action": "check_update", "current_version": "1", "skill_id": "sk"}


# ── hm tabular ─────────────────────────────────────────────────


@respx.mock
def test_tabular_routes_and_bodies(cfg):
    outline = respx.post(f"{BASE}/tabular/outline").respond(json={"file_id": "f", "sheets": []})
    rng = respx.post(f"{BASE}/tabular/range").respond(json={"rows": []})
    search = respx.post(f"{BASE}/tabular/search").respond(json={"hits": []})
    trace = respx.post(f"{BASE}/tabular/trace").respond(json={"nodes": []})

    assert runner.invoke(app, ["tabular", "outline", "f"]).exit_code == 0
    assert _body(outline) == {"mode": "outline", "file_id": "f"}
    assert runner.invoke(app, ["tabular", "range", "f", "-s", "Sheet1", "-r", "A1:C3"]).exit_code == 0
    assert _body(rng) == {"mode": "range", "file_id": "f", "sheet": "Sheet1", "range": "A1:C3"}
    assert runner.invoke(app, ["tabular", "search", "f", "revenue"]).exit_code == 0
    assert _body(search) == {"mode": "search", "file_id": "f", "query": "revenue"}
    assert runner.invoke(app, ["tabular", "trace", "f", "-s", "M", "-c", "F12", "-d", "dependents"]).exit_code == 0
    assert _body(trace) == {"mode": "trace", "file_id": "f", "sheet": "M", "cell": "F12", "direction": "dependents"}


@pytest.mark.parametrize(
    "argv",
    [
        ["tabular", "range", "f", "--sheet", "S"],  # --range is required
        ["tabular", "trace", "f", "--sheet", "S"],  # --cell is required
        ["tabular", "trace", "f", "-s", "S", "-c", "A1", "-d", "sideways"],
        ["tabular", "search", "f", "  "],
        ["tabular", "outline", "f", "--max-sheets", "501"],
        ["tabular", "search", "f", "q", "--limit", "51"],
    ],
)
@respx.mock
def test_tabular_usage_errors(cfg, argv):
    route = respx.route(host="api.example.com").respond(json={})
    assert runner.invoke(app, argv).exit_code == ExitCode.USAGE
    assert not route.called


# ── --json output, errors and exit codes ───────────────────────


@respx.mock
def test_json_flag_before_or_after_the_command(cfg):
    respx.get(f"{BASE}/overview").respond(json={"total_nodes": 3, "types": {"fact": 3}})
    for argv in (["--json", "overview"], ["overview", "--json"]):
        result = runner.invoke(app, argv)
        assert result.exit_code == 0
        assert result.stdout == '{"total_nodes":3,"types":{"fact":3}}\n'
    human = runner.invoke(app, ["overview"])
    assert json.loads(human.stdout) == {"total_nodes": 3, "types": {"fact": 3}}
    assert human.stdout.count("\n") > 1  # indented


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [
        (400, ExitCode.REJECTED),
        (401, ExitCode.AUTH),
        (402, ExitCode.FORBIDDEN),
        (403, ExitCode.FORBIDDEN),
        (404, ExitCode.NOT_FOUND),
        (409, ExitCode.REJECTED),
        (410, ExitCode.NOT_FOUND),
        (413, ExitCode.REJECTED),
        (422, ExitCode.REJECTED),
        (429, ExitCode.RATE_LIMITED),
        (500, ExitCode.SERVER),
        (503, ExitCode.SERVER),
    ],
)
@respx.mock
def test_http_errors_map_to_stable_exit_codes(cfg, status, exit_code):
    envelope = {"error": "some_code", "detail": "it failed", "retryable": status >= 500, "request_id": "r1"}
    respx.post(f"{BASE}/recall").respond(status, json=envelope)
    result = runner.invoke(app, ["--json", "recall", "q"])
    assert result.exit_code == exit_code
    assert result.stdout == ""
    error = json.loads(result.stderr)
    assert error == {
        "error": "some_code",
        "detail": "it failed" + (" (run `hm login` to re-authenticate)" if status == 401 else ""),
        "exit_code": int(exit_code),
        "status": status,
        "retryable": status >= 500,
        "request_id": "r1",
    }


@respx.mock
def test_human_error_on_stderr(cfg):
    respx.get(url__regex=rf"{BASE}/relationships/.*").respond(
        404, json={"error": "not_found", "detail": "node not found: k"}
    )
    result = runner.invoke(app, ["relationships", "k"])
    assert result.exit_code == ExitCode.NOT_FOUND
    assert "Error (404): node not found: k" in result.stderr
    assert result.stdout == ""


@respx.mock
def test_network_error_exit_code(cfg):
    respx.get(f"{BASE}/overview").mock(side_effect=httpx.ConnectError("refused"))
    result = runner.invoke(app, ["--json", "overview"])
    assert result.exit_code == ExitCode.NETWORK
    assert json.loads(result.stderr)["error"] == "network_error"


def test_missing_credentials_exit_code():
    result = runner.invoke(app, ["--json", "overview"])
    assert result.exit_code == ExitCode.AUTH
    assert json.loads(result.stderr)["error"] == "no_credentials"


def test_usage_error_as_json():
    result = runner.invoke(app, ["recall", "--json"])
    assert result.exit_code == ExitCode.USAGE
    error = json.loads(result.stderr)
    assert error["error"] == "usage_error"
    assert "query" in error["detail"].lower()


def test_json_after_double_dash_is_an_argument(cfg):
    with respx.mock() as mock:
        route = mock.post(f"{BASE}/recall").respond(json={})
        result = runner.invoke(app, ["recall", "--", "--json"])
    assert result.exit_code == 0
    assert _body(route) == {"query": "--json"}
    assert result.stdout.count("\n") > 0


@respx.mock
def test_health_shape(cfg):
    payload = {"status": "degraded", "checks": {"runtime": "ok", "oauth_state": "ok", "graph_writes": "fenced"}}
    respx.get(f"{BASE}/health").respond(json=payload)
    result = runner.invoke(app, ["--json", "health"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == payload


@respx.mock
def test_ready_not_ready_is_a_server_error(cfg):
    respx.get(f"{BASE}/ready").respond(503, json={"status": "not_ready"})
    assert runner.invoke(app, ["ready"]).exit_code == ExitCode.SERVER


def test_version_json():
    result = runner.invoke(app, ["--json", "version"])
    assert json.loads(result.stdout) == {"version": __version__}


# ── hm export (asynchronous) ───────────────────────────────────

DOC = b'{"nodes":[{"key":"a"}],"edges":[]}'


def _status(state: str, **extra) -> dict:
    body = {"export_id": "ex1", "status": state, "status_url": "/api/v1/memory/exports/ex1"}
    body.update(extra)
    return body


def _published(doc: bytes = DOC, **extra) -> dict:
    return _status(
        "published",
        bytes=len(doc),
        sha256=hashlib.sha256(doc).hexdigest(),
        download_url="/api/v1/memory/exports/ex1/download?token=tok123",
        **extra,
    )


@pytest.fixture
def no_sleep():
    with patch("hypermemory_cli.commands.admin.time.sleep") as sleep:
        yield sleep


@respx.mock
def test_export_create_poll_download_to_stdout(cfg, no_sleep):
    create = respx.post(f"{BASE}/exports").respond(202, json=_status("queued"))
    poll = respx.get(f"{BASE}/exports/ex1").mock(
        side_effect=[
            httpx.Response(200, json=_status("queued")),
            httpx.Response(200, json=_status("running")),
            httpx.Response(200, json=_published()),
        ]
    )
    download = respx.get(f"{BASE}/exports/ex1/download").respond(200, content=DOC)
    result = runner.invoke(app, ["export", "--interval", "1"])
    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == DOC
    assert create.calls.last.request.headers["idempotency-key"]
    assert create.calls.last.request.headers["authorization"] == "Bearer hm_test"
    assert poll.call_count == 3
    assert no_sleep.call_count == 2
    assert download.calls.last.request.url.params["token"] == "tok123"
    assert download.calls.last.request.headers["authorization"] == "Bearer hm_test"


@respx.mock
def test_export_to_file_prints_summary(cfg, tmp_path, no_sleep):
    respx.post(f"{BASE}/exports").respond(202, json=_status("queued"))
    respx.get(f"{BASE}/exports/ex1").respond(200, json=_published(node_count=1))
    respx.get(f"{BASE}/exports/ex1/download").respond(200, content=DOC)
    target = tmp_path / "backup.json"
    result = runner.invoke(app, ["--json", "export", "-o", str(target)])
    assert result.exit_code == 0, result.output
    assert target.read_bytes() == DOC
    summary = json.loads(result.stdout)
    assert summary["output"] == str(target)
    assert summary["written_bytes"] == len(DOC)
    assert summary["node_count"] == 1
    assert "download_url" not in summary  # the short-lived token is not echoed
    assert not list(tmp_path.glob(".*.part"))


@respx.mock
def test_export_no_wait_prints_export_id(cfg):
    respx.post(f"{BASE}/exports").respond(202, json=_status("queued"))
    poll = respx.get(f"{BASE}/exports/ex1").respond(200, json=_status("queued"))
    result = runner.invoke(app, ["--json", "export", "--no-wait"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["export_id"] == "ex1"
    assert not poll.called


@respx.mock
def test_export_resume_by_id(cfg, no_sleep):
    create = respx.post(f"{BASE}/exports").respond(202, json=_status("queued"))
    respx.get(f"{BASE}/exports/ex1").respond(200, json=_published())
    respx.get(f"{BASE}/exports/ex1/download").respond(200, content=DOC)
    result = runner.invoke(app, ["export", "--export-id", "ex1"])
    assert result.exit_code == 0
    assert result.stdout_bytes == DOC
    assert not create.called


@pytest.mark.parametrize("state", ["failed", "expired"])
@respx.mock
def test_export_failure_exits_incomplete(cfg, no_sleep, state):
    respx.post(f"{BASE}/exports").respond(202, json=_status("queued"))
    respx.get(f"{BASE}/exports/ex1").respond(200, json=_status(state, error_code="graph_read_failed"))
    download = respx.get(f"{BASE}/exports/ex1/download").respond(200, content=DOC)
    result = runner.invoke(app, ["--json", "export"])
    assert result.exit_code == ExitCode.INCOMPLETE
    error = json.loads(result.stderr)
    assert error["error"] == f"export_{state}"
    assert "graph_read_failed" in error["detail"]
    assert not download.called
    assert result.stdout == ""


@respx.mock
def test_export_timeout_exits_incomplete(cfg, no_sleep):
    respx.post(f"{BASE}/exports").respond(202, json=_status("queued"))
    respx.get(f"{BASE}/exports/ex1").respond(200, json=_status("running"))
    clock = iter([0.0, 0.0, 0.5, 1.0, 5.0, 10.0])
    with patch("hypermemory_cli.commands.admin.time.monotonic", side_effect=lambda: next(clock)):
        result = runner.invoke(app, ["--json", "export", "--timeout", "2", "--interval", "1"])
    assert result.exit_code == ExitCode.INCOMPLETE
    error = json.loads(result.stderr)
    assert error["error"] == "export_timeout"
    assert "hm export --export-id ex1" in error["detail"]


@respx.mock
def test_export_integrity_mismatch_keeps_no_file(cfg, tmp_path, no_sleep):
    respx.post(f"{BASE}/exports").respond(202, json=_status("queued"))
    respx.get(f"{BASE}/exports/ex1").respond(200, json=_published())
    respx.get(f"{BASE}/exports/ex1/download").respond(200, content=DOC + b" ")
    target = tmp_path / "backup.json"
    result = runner.invoke(app, ["--json", "export", "-o", str(target)])
    assert result.exit_code == ExitCode.ERROR
    assert json.loads(result.stderr)["error"] == "integrity_error"
    assert not target.exists()
    assert not list(tmp_path.glob(".*.part"))


@respx.mock
def test_export_expired_download_token(cfg, no_sleep):
    respx.post(f"{BASE}/exports").respond(202, json=_status("queued"))
    respx.get(f"{BASE}/exports/ex1").respond(200, json=_published())
    respx.get(f"{BASE}/exports/ex1/download").respond(
        404, json={"error": "not_found", "detail": "Download link is invalid or expired."}
    )
    result = runner.invoke(app, ["export"])
    assert result.exit_code == ExitCode.NOT_FOUND
    assert "Download link is invalid or expired." in result.stderr


@respx.mock
def test_retired_sync_export_route_is_not_called(cfg, no_sleep):
    retired = respx.get(f"{BASE}/export").respond(410, json={"code": "export_moved"})
    respx.post(f"{BASE}/exports").respond(202, json=_status("queued"))
    respx.get(f"{BASE}/exports/ex1").respond(200, json=_published())
    respx.get(f"{BASE}/exports/ex1/download").respond(200, content=DOC)
    assert runner.invoke(app, ["export"]).exit_code == 0
    assert not retired.called


# ── hm login --api-key ─────────────────────────────────────────


@respx.mock
def test_login_api_key_validates_then_saves_to_keyring(memory_keyring):
    overview = respx.get("https://api.hypermemory.io/api/v1/memory/overview").respond(json={"total_nodes": 1})
    result = runner.invoke(app, ["--json", "login", "--api-key", "hm_live_key_1234"])
    assert result.exit_code == 0, result.output
    assert overview.calls.last.request.headers["authorization"] == "Bearer hm_live_key_1234"
    assert json.loads(result.stdout) == {
        "status": "logged_in",
        "auth_type": "api_key",
        "credential_store": "keyring",
        "api_url": "https://api.hypermemory.io",
    }
    assert memory_keyring.store[("hypermemory-cli", "api_key")] == "hm_live_key_1234"
    assert "api_key" not in _load_config_file()
    assert load_config().api_key == "hm_live_key_1234"


@respx.mock
def test_login_api_key_from_stdin_honours_api_url_env(monkeypatch):
    monkeypatch.setenv("HYPERMEMORY_API_URL", "https://stage.example.com/")
    route = respx.get("https://stage.example.com/api/v1/memory/overview").respond(json={})
    result = runner.invoke(app, ["login", "--api-key"], input="hm_from_stdin\n")
    assert result.exit_code == 0, result.output
    assert route.calls.last.request.headers["authorization"] == "Bearer hm_from_stdin"
    assert _load_config_file()["api_url"] == "https://stage.example.com"


@respx.mock
def test_login_rejected_api_key_is_not_saved(memory_keyring):
    respx.get("https://api.hypermemory.io/api/v1/memory/overview").respond(
        401, json={"error": "unauthorized", "detail": "invalid API key"}
    )
    result = runner.invoke(app, ["--json", "login", "--api-key", "hm_bad"])
    assert result.exit_code == ExitCode.AUTH
    assert memory_keyring.store == {}
    assert _load_config_file() == {}


def test_login_key_without_flag_is_a_usage_error():
    assert runner.invoke(app, ["login", "hm_x"]).exit_code == ExitCode.USAGE


def test_login_empty_stdin_key_is_a_usage_error():
    assert runner.invoke(app, ["login", "--api-key"], input="\n").exit_code == ExitCode.USAGE


def test_config_reports_credential_store(memory_keyring):
    from hypermemory_cli.config import save_config

    save_config(api_key="hm_abcdefghijkl", api_url=API)
    with patch("hypermemory_cli.main.load_config", wraps=load_config):
        result = runner.invoke(app, ["--json", "config"])
    assert json.loads(result.stdout) == {
        "auth_type": "api_key",
        "credential": "hm_abc...ijkl",
        "api_url": API,
        "credential_store": "keyring",
    }
    assert runner.invoke(app, ["config", "--clear-key"]).exit_code == 0
    assert ("hypermemory-cli", "api_key") not in memory_keyring.store
