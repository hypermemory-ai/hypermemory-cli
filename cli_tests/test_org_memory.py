"""Organization memory: the per-project binding store, `hm org`, `hm recall --org` and its
rendering of organization_memory, and the hooks' organization behaviour. HTTP is mocked with respx."""

# ruff: noqa: F811  (pytest fixtures are imported from setup_env)

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx

from cli_tests.conftest import make_runner
from hypermemory_cli import org_memory, projects
from hypermemory_cli.commands import recall as recall_command
from hypermemory_cli.config import Config
from hypermemory_cli.errors import ExitCode, HyperMemoryError
from hypermemory_cli.main import app

from .setup_env import API as HOOK_API
from .setup_env import (  # noqa: F401  (fixtures)
    api_mock,
    env,
    git_init,
    real_config_untouched,
)

API = "https://api.example.com"
BASE = f"{API}/api/v1/memory"
runner = make_runner()

ACME = {"organization_id": "org_acme", "name": "Acme"}
BETA = {"organization_id": "org_beta", "name": "Beta Corp"}
OWN = [{"key": "decision_jwt", "node_type": "decision", "description": "We use JWT."}]
ORG_RESULTS = [{"key": "policy_pricing", "node_type": "preference", "description": "List prices are fixed."}]


def _included(**overrides) -> dict:
    memory = {
        "status": "included",
        "organizations": [ACME, BETA],
        "organization_id": "org_acme",
        "name": "Acme",
        "graph_id": "graph_acme",
        "count": 1,
        "results": ORG_RESULTS,
        "_search_meta": {"search_source": "hybrid"},
    }
    memory.update(overrides)
    return memory


ORG_MEMORY = {
    "included": _included(),
    "selection_required": {"status": "selection_required", "organizations": [ACME, BETA]},
    "excluded": {"status": "excluded", "organizations": [ACME, BETA]},
    "selected_graph": {
        "status": "selected_graph",
        "organizations": [ACME],
        "organization_id": "org_acme",
        "name": "Acme",
        "graph_id": "graph_acme",
    },
    "failed": {"status": "failed", "organizations": [ACME], "error": "organization search timed out"},
}


@pytest.fixture
def cfg():
    with patch("hypermemory_cli.main.load_config", return_value=Config(api_key="hm_test", api_url=API)):
        yield


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A git repository as the working directory, entered through a subdirectory."""
    root = git_init(tmp_path / "repo")
    sub = root / "src" / "pkg"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    return root


def _body(route: respx.Route) -> dict:
    return json.loads(route.calls.last.request.content)


def _bind(root: Path, organization_id: str, name: str = "") -> None:
    projects.bind(root, projects.Binding(organization_id=organization_id, name=name))


# ── Project root and binding store ───────────────────────────────────────────


def test_project_root_is_the_repository_main_working_tree(project):
    assert projects.project_root() == project
    assert projects.project_root(project / "src") == project


def test_linked_worktrees_share_the_main_working_tree(project, tmp_path):
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)

    git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    linked = tmp_path / "linked"
    git("worktree", "add", "-q", str(linked))
    assert projects.project_root(linked) == project


def test_project_root_outside_git_is_the_resolved_directory(tmp_path, monkeypatch):
    real = tmp_path / "plain"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks is not permitted on this machine")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert projects.project_root(link) == real.resolve()


def test_project_root_of_a_missing_directory_is_an_error(tmp_path):
    with pytest.raises(HyperMemoryError, match="not a directory"):
        projects.project_root(tmp_path / "gone")


def test_bindings_round_trip_in_the_documented_format(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _bind(a, "org_acme", "Acme")
    _bind(b, "none")
    assert projects.binding_for(a) == projects.Binding("org_acme", "Acme")
    assert projects.binding_for(b).excluded
    assert projects.binding_for(tmp_path / "c") is None
    path = projects.bindings_path()
    assert json.loads(path.read_text()) == {
        "version": 1,
        "projects": {
            str(a): {"organization_id": "org_acme", "name": "Acme"},
            str(b): {"organization_id": "none", "name": ""},
        },
    }
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert projects.clear(a) is True
    assert projects.clear(a) is False
    assert list(projects.load_bindings()) == [str(b)]


@pytest.mark.parametrize(
    ("document", "problem"),
    [
        ("{not json", "is not valid JSON"),
        ("[]", 'exactly "version" and "projects"'),
        ('{"version": 2, "projects": {}}', "has version 2"),
        ('{"version": 1, "projects": []}', '"projects" value that is not an object'),
        ('{"version": 1, "projects": {}, "extra": 1}', 'exactly "version" and "projects"'),
        ('{"version": 1, "projects": {"relative/dir": {"organization_id": "o", "name": ""}}}', "not an absolute path"),
        ('{"version": 1, "projects": {"/p": {"organization_id": "o"}}}', 'exactly "organization_id" and "name"'),
        ('{"version": 1, "projects": {"/p": {"organization_id": "", "name": ""}}}', "empty or non-string"),
        ('{"version": 1, "projects": {"/p": {"organization_id": "o", "name": 3}}}', "non-string name"),
        ('{"version": 1, "projects": {"/p": {"organization_id": "none", "name": "Acme"}}}', 'bound to "none"'),
    ],
)
def test_malformed_bindings_file_is_an_error_naming_the_file(document, problem, tmp_path):
    if os.name == "nt":
        document = document.replace('"/p"', json.dumps(str(tmp_path / "p")))
    path = projects.bindings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document)
    with pytest.raises(HyperMemoryError) as caught:
        projects.load_bindings()
    assert str(path) in caught.value.message
    assert problem in caught.value.message
    assert caught.value.code == "invalid_projects_file"


# ── hm org ───────────────────────────────────────────────────────────────────


@respx.mock
def test_org_list_marks_the_bound_organization(cfg, project):
    respx.get(f"{BASE}/overview").respond(json={"total_nodes": 1, "organizations": [ACME, BETA]})
    _bind(project, "org_beta", "Beta Corp")
    result = runner.invoke(app, ["--json", "org", "list"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "project": str(project),
        "binding": {"organization_id": "org_beta", "name": "Beta Corp"},
        "organizations": [{**ACME, "bound": False}, {**BETA, "bound": True}],
    }


@respx.mock
def test_org_list_for_a_user_in_no_organization(cfg, project):
    respx.get(f"{BASE}/overview").respond(json={"total_nodes": 1})
    result = runner.invoke(app, ["--json", "org", "list"])
    assert json.loads(result.stdout) == {"project": str(project), "binding": None, "organizations": []}


@respx.mock
def test_org_list_rejects_malformed_organizations(cfg, project):
    respx.get(f"{BASE}/overview").respond(json={"organizations": [{"organization_id": "org_x"}]})
    result = runner.invoke(app, ["--json", "org", "list"])
    assert result.exit_code == ExitCode.ERROR
    assert "malformed organizations" in json.loads(result.stderr)["detail"]


@respx.mock
def test_org_use_validates_the_id_and_binds_the_project(cfg, project):
    respx.get(f"{BASE}/overview").respond(json={"organizations": [ACME, BETA]})
    result = runner.invoke(app, ["--json", "org", "use", "org_acme"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"project": str(project), "binding": ACME}
    assert projects.binding_for(project) == projects.Binding("org_acme", "Acme")

    rejected = runner.invoke(app, ["--json", "org", "use", "org_other"])
    assert rejected.exit_code == ExitCode.REJECTED
    detail = json.loads(rejected.stderr)["detail"]
    assert "'org_other' is not one of your organizations" in detail
    assert "Acme (org_acme), Beta Corp (org_beta)" in detail
    assert projects.binding_for(project) == projects.Binding("org_acme", "Acme")  # unchanged


@respx.mock
def test_org_use_none_needs_no_server(cfg, project):
    result = runner.invoke(app, ["--json", "org", "use", "none"])
    assert result.exit_code == 0, result.output
    assert not respx.calls
    assert json.loads(result.stdout)["binding"] == {"organization_id": "none", "name": ""}
    assert projects.binding_for(project).excluded


@respx.mock
def test_org_use_for_a_user_in_no_organization(cfg, project):
    respx.get(f"{BASE}/overview").respond(json={"total_nodes": 0})
    result = runner.invoke(app, ["--json", "org", "use", "org_acme"])
    assert result.exit_code == ExitCode.REJECTED
    assert "(you belong to no organization); only 'none' applies" in json.loads(result.stderr)["detail"]
    assert projects.binding_for(project) is None


def test_org_use_rejects_an_empty_id(cfg, project):
    result = runner.invoke(app, ["org", "use", " "])
    assert result.exit_code == ExitCode.USAGE


def test_org_show_and_clear(cfg, project):
    shown = runner.invoke(app, ["--json", "org", "show"])
    assert json.loads(shown.stdout) == {"project": str(project), "binding": None}
    _bind(project, "org_acme", "Acme")
    shown = runner.invoke(app, ["--json", "org", "show"])
    assert json.loads(shown.stdout) == {"project": str(project), "binding": ACME}
    cleared = runner.invoke(app, ["--json", "org", "clear"])
    assert json.loads(cleared.stdout) == {"project": str(project), "cleared": True}
    again = runner.invoke(app, ["--json", "org", "clear"])
    assert json.loads(again.stdout) == {"project": str(project), "cleared": False}
    assert projects.binding_for(project) is None


def test_org_commands_fail_visibly_on_a_malformed_bindings_file(cfg, project):
    path = projects.bindings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken")
    result = runner.invoke(app, ["--json", "org", "show"])
    assert result.exit_code == ExitCode.ERROR
    assert f"{path} is not valid JSON" in json.loads(result.stderr)["detail"]


# ── hm recall ────────────────────────────────────────────────────────────────


@respx.mock
def test_recall_sends_the_project_binding(cfg, project):
    route = respx.post(f"{BASE}/recall").respond(json={"count": 0, "results": []})
    assert runner.invoke(app, ["recall", "pricing"]).exit_code == 0
    assert _body(route) == {"query": "pricing"}  # unbound: nothing sent
    _bind(project, "org_beta", "Beta Corp")
    assert runner.invoke(app, ["recall", "pricing"]).exit_code == 0
    assert _body(route) == {"query": "pricing", "organization_id": "org_beta"}
    _bind(project, "none")
    assert runner.invoke(app, ["recall", "pricing"]).exit_code == 0
    assert _body(route) == {"query": "pricing", "organization_id": "none"}


@respx.mock
def test_recall_org_option_overrides_the_binding(cfg, project):
    _bind(project, "org_beta", "Beta Corp")
    route = respx.post(f"{BASE}/recall").respond(json={"count": 0, "results": []})
    assert runner.invoke(app, ["recall", "pricing", "--org", "org_acme"]).exit_code == 0
    assert _body(route) == {"query": "pricing", "organization_id": "org_acme"}
    assert runner.invoke(app, ["recall", "pricing", "--org", "none"]).exit_code == 0
    assert _body(route)["organization_id"] == "none"
    assert runner.invoke(app, ["recall", "pricing", "--org", ""]).exit_code == ExitCode.USAGE


@respx.mock
def test_recall_with_an_unknown_organization_reports_the_server_rejection(cfg, project):
    respx.post(f"{BASE}/recall").respond(400, json={"detail": "organization_id is not one of your organizations"})
    result = runner.invoke(app, ["--json", "recall", "pricing", "--org", "org_x"])
    assert result.exit_code == ExitCode.REJECTED
    assert "not one of your organizations" in result.stderr


@respx.mock
@pytest.mark.parametrize("status", sorted(ORG_MEMORY))
def test_recall_json_mode_prints_the_server_answer_unchanged(cfg, project, status):
    answer = {"count": 1, "results": OWN, "_search_meta": {}, "organization_memory": ORG_MEMORY[status]}
    respx.post(f"{BASE}/recall").respond(json=answer)
    result = runner.invoke(app, ["--json", "recall", "pricing"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == answer
    assert result.stderr == ""


@respx.mock
@pytest.mark.parametrize(
    ("status", "notice"),
    [
        (
            "selection_required",
            "No organization memory included: you belong to 2 organizations (Acme (org_acme), Beta Corp (org_beta)) "
            "and this project is not bound to one. Run `hm org use <organization_id>`, or `hm org use none` for "
            "personal memory only.",
        ),
        (
            "failed",
            "Organization memory failed: organization search timed out. The results shown are your own memory only.",
        ),
        ("included", None),
        ("excluded", None),
        ("selected_graph", None),
    ],
)
def test_recall_piped_output_is_json_with_notices_on_stderr(cfg, project, status, notice):
    answer = {"count": 1, "results": OWN, "organization_memory": ORG_MEMORY[status]}
    respx.post(f"{BASE}/recall").respond(json=answer)
    result = runner.invoke(app, ["recall", "pricing"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == answer
    assert result.stderr.strip() == (notice or "")


@respx.mock
def test_recall_without_organization_memory_is_unchanged(cfg, project):
    answer = {"count": 1, "results": OWN}
    respx.post(f"{BASE}/recall").respond(json=answer)
    result = runner.invoke(app, ["recall", "pricing"])
    assert json.loads(result.stdout) == answer
    assert result.stderr == ""


@respx.mock
@pytest.mark.parametrize(
    "memory",
    [
        {"status": "mystery", "organizations": []},
        {"status": "included", "organizations": [ACME]},
        {"status": "failed", "organizations": [ACME]},
        {"status": "excluded"},
        _included(count=-1),
        _included(results=["x"]),
    ],
)
def test_recall_rejects_a_malformed_organization_memory(cfg, project, memory):
    respx.post(f"{BASE}/recall").respond(json={"count": 0, "results": [], "organization_memory": memory})
    result = runner.invoke(app, ["--json", "recall", "pricing"])
    assert result.exit_code == ExitCode.ERROR
    assert "malformed organization_memory" in json.loads(result.stderr)["detail"]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("included", ["Organization memory: Acme", "(1 results)", "policy_pricing", "decision_jwt"]),
        ("selected_graph", ["Organization memory: Acme", "results above are its memory"]),
        ("excluded", ["not included (organization set to none"]),
        ("selection_required", ["hm org use <organization_id>", "Beta Corp (org_beta)"]),
        ("failed", ["organization search timed out"]),
    ],
)
def test_terminal_rendering_shows_organization_memory_under_its_heading(capsys, status, expected):
    data = {"count": 1, "results": OWN, "organization_memory": ORG_MEMORY[status]}
    recall_command._render_recall(data, org_memory.from_recall(data))
    out = " ".join(capsys.readouterr().out.split())  # undo the console's line wrapping
    for text in expected:
        assert text in out
    own_part = out.split("Organization memory")[0]
    assert "policy_pricing" not in own_part  # organization results come after the user's own


# ── Hooks ────────────────────────────────────────────────────────────────────

RECALL_URL = f"{HOOK_API}/api/v1/memory/recall"
OVERVIEW_URL = f"{HOOK_API}/api/v1/memory/overview"
HOOK_RUNNER = make_runner()


def _hook(event: str, agent: str, payload: dict):
    result = HOOK_RUNNER.invoke(app, ["hook", event, "--agent", agent], input=json.dumps(payload))
    assert result.exit_code == 0, result.output
    return result


def _context(result) -> str:
    return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]


def _prompt(cwd: Path | None = None) -> dict:
    payload = {"session_id": "s1", "turn_id": "t1", "prompt": "What is our pricing policy?", "model": "m"}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return payload


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_prompt_hook_sends_the_binding_and_injects_org_results_after_own(env, api_mock, agent):
    repo = git_init(env.tmp / "client-repo")
    (repo / "app").mkdir()
    _bind(repo, "org_acme", "Acme")
    route = api_mock.post(RECALL_URL).respond(
        json={"count": 1, "results": OWN, "organization_memory": ORG_MEMORY["included"]}
    )
    context = _context(_hook("user-prompt-submit", agent, _prompt(repo / "app")))
    assert _body(route) == {"query": "What is our pricing policy?", "organization_id": "org_acme"}
    own = context.index("- decision_jwt [decision]: We use JWT.")
    org = context.index("HyperMemory organization memory from Acme (organization org_acme), top 1")
    assert own < org < context.index("- policy_pricing [preference]: List prices are fixed.")


def test_prompt_hook_unbound_project_sends_no_organization_and_passes_selection_through(env, api_mock):
    route = api_mock.post(RECALL_URL).respond(
        json={"count": 1, "results": OWN, "organization_memory": ORG_MEMORY["selection_required"]}
    )
    result = _hook("user-prompt-submit", "claude", _prompt())
    context = _context(result)
    assert _body(route) == {"query": "What is our pricing policy?"}
    assert f"This project ({env.tmp.resolve()}) is not bound to an organization" in context
    assert "Acme (org_acme), Beta Corp (org_beta)" in context
    assert "ask the user which organization" in context
    assert "`hm org use ORGANIZATION_ID`" in context and "`hm org use none`" in context
    assert result.stderr == ""


def test_prompt_hook_passes_an_org_failure_through(env, api_mock):
    api_mock.post(RECALL_URL).respond(json={"count": 1, "results": OWN, "organization_memory": ORG_MEMORY["failed"]})
    result = _hook("user-prompt-submit", "codex", _prompt())
    context = _context(result)
    assert "- decision_jwt [decision]" in context
    assert "HyperMemory organization memory failed (organization search timed out)" in context
    assert "organization recall failed: organization search timed out" in result.stderr


@pytest.mark.parametrize(("status", "line"), [("excluded", None), ("selected_graph", "the Acme organization's graph")])
def test_prompt_hook_excluded_and_selected_graph(env, api_mock, status, line):
    api_mock.post(RECALL_URL).respond(json={"count": 1, "results": OWN, "organization_memory": ORG_MEMORY[status]})
    context = _context(_hook("user-prompt-submit", "claude", _prompt()))
    if line is None:
        assert "organization memory" not in context.lower().split("=== hypermemory-cli skill")[0]
    else:
        assert line in context


def test_prompt_hook_reports_a_malformed_org_memory_but_keeps_own_results(env, api_mock):
    api_mock.post(RECALL_URL).respond(json={"count": 1, "results": OWN, "organization_memory": {"status": "?"}})
    result = _hook("user-prompt-submit", "claude", _prompt())
    context = _context(result)
    assert "- decision_jwt [decision]" in context
    assert "HyperMemory organization memory: unreadable" in context
    assert "organization memory is malformed" in result.stderr


def test_prompt_hook_does_not_recall_with_a_malformed_bindings_file(env, api_mock):
    route = api_mock.post(RECALL_URL).respond(json={"count": 0, "results": []})
    path = projects.bindings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"version": 9, "projects": {}}')
    result = _hook("user-prompt-submit", "claude", _prompt())
    assert not route.called
    assert "HyperMemory recall: not run" in _context(result)
    assert "projects.json has version 9" in result.stderr


def test_prompt_hook_names_the_binding_when_the_server_rejects_it(env, api_mock):
    _bind(env.tmp.resolve(), "org_left", "Old Co")
    api_mock.post(RECALL_URL).respond(400, json={"detail": "organization_id is not one of your organizations"})
    result = _hook("user-prompt-submit", "claude", _prompt())
    context = _context(result)
    assert "HyperMemory recall: failed" in context
    assert "bound to the organization Old Co (org_left)" in context
    assert "`hm org use none`" in context


def test_prompt_hook_rejects_a_relative_payload_cwd(env, api_mock):
    route = api_mock.post(RECALL_URL).respond(json={"count": 0, "results": []})
    payload = {**_prompt(), "cwd": "relative/dir"}
    result = _hook("user-prompt-submit", "claude", payload)
    assert not route.called
    assert "cwd is not an absolute path" in _context(result)


@pytest.mark.skipif(os.name == "nt", reason="Kimi integration is not supported on native Windows")
def test_kimi_prompt_hook_uses_the_binding(env, api_mock):
    _bind(env.tmp.resolve(), "none")
    route = api_mock.post(RECALL_URL).respond(
        json={"count": 1, "results": OWN, "organization_memory": ORG_MEMORY["excluded"]}
    )
    payload = {"session_id": "k1", "cwd": str(env.tmp), "prompt": [{"type": "text", "text": "pricing policy?"}]}
    result = _hook("user-prompt-submit", "kimi", payload)
    assert _body(route) == {"query": "pricing policy?", "organization_id": "none"}
    assert "- decision_jwt [decision]" in json.loads(result.stdout)["message"]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_session_start_asks_which_organization_when_unbound_with_several(env, api_mock, agent):
    api_mock.get(OVERVIEW_URL).respond(json={"total_nodes": 3, "organizations": [ACME, BETA]})
    context = _context(_hook("session-start", agent, {"session_id": "s1", "cwd": str(env.tmp)}))
    question = context
    assert "the user belongs to 2 organizations" in question
    assert "Before any other work, ask the user which organization this project belongs to" in question
    assert "1. Acme (`hm org use org_acme`)" in question
    assert "2. Beta Corp (`hm org use org_beta`)" in question
    assert "3. None, personal memory only (`hm org use none`)" in question


@pytest.mark.parametrize("overview", [{"total_nodes": 1}, {"total_nodes": 1, "organizations": [ACME]}])
def test_session_start_adds_nothing_with_zero_or_one_organization(env, api_mock, overview):
    route = api_mock.get(OVERVIEW_URL).respond(json=overview)
    context = _context(_hook("session-start", "claude", {"session_id": "s1"}))
    assert route.called
    assert "the user belongs to" not in context


def test_session_start_skips_the_lookup_for_a_bound_project(env, api_mock):
    repo = git_init(env.tmp / "bound")
    _bind(repo, "org_beta", "Beta Corp")
    route = api_mock.get(OVERVIEW_URL).respond(json={"organizations": [ACME, BETA]})
    context = _context(_hook("session-start", "claude", {"session_id": "s1", "cwd": str(repo)}))
    assert not route.called
    assert "the user belongs to" not in context


@pytest.mark.parametrize(
    ("failure", "note"),
    [
        (httpx.ConnectError("refused"), "organization check failed"),
        (httpx.Response(401, json={"detail": "expired"}), "hm login"),
        (httpx.Response(200, json={"organizations": "Acme"}), "overview answer is malformed"),
    ],
)
def test_session_start_fails_open_when_the_organization_lookup_fails(env, api_mock, failure, note):
    route = api_mock.get(OVERVIEW_URL)
    if isinstance(failure, httpx.Response):
        route.mock(return_value=failure)
    else:
        route.mock(side_effect=failure)
    result = _hook("session-start", "codex", {"session_id": "s1"})
    assert "hypermemory-cli SKILL" in _context(result)
    assert note in result.stderr


def test_session_start_without_login_skips_the_lookup_with_a_note(env, api_mock, monkeypatch):
    monkeypatch.delenv("HYPERMEMORY_API_KEY")
    route = api_mock.get(OVERVIEW_URL).respond(json={"organizations": [ACME, BETA]})
    result = _hook("session-start", "claude", {"session_id": "s1"})
    assert not route.called
    assert "— mandatory, every turn" in _context(result)
    assert "organization check skipped" in result.stderr


def test_binding_made_by_hm_org_use_is_what_the_hook_sends(env, api_mock, monkeypatch):
    """The agent answers the session-start question with `hm org use`; the next prompt uses it."""
    repo = git_init(env.tmp / "work")
    (repo / "docs").mkdir()
    monkeypatch.chdir(repo / "docs")
    api_mock.get(OVERVIEW_URL).respond(json={"organizations": [ACME, BETA]})
    used = runner.invoke(app, ["--json", "org", "use", "org_beta"])
    assert used.exit_code == 0, used.output
    assert json.loads(used.stdout)["project"] == str(repo)
    route = api_mock.post(RECALL_URL).respond(json={"count": 0, "results": []})
    _hook("user-prompt-submit", "claude", _prompt(repo))
    assert _body(route)["organization_id"] == "org_beta"
