"""hm skill install: a published agent skill written to disk as SKILL.md plus its
supporting files, validated before anything is written and moved into place
atomically; hm skill get --output refuses skills that have supporting files.
HTTP is mocked with respx."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
import respx

from cli_tests.conftest import make_runner
from hypermemory_cli.config import Config
from hypermemory_cli.errors import ExitCode
from hypermemory_cli.main import app

API = "https://api.example.com"
BASE = f"{API}/api/v1/memory"
runner = make_runner()

SKILL_MD = "---\nname: team-api\ndescription: Calls the team API\n---\nSee [the API](references/api.md).\n"


@pytest.fixture
def cfg():
    with patch("hypermemory_cli.main.load_config", return_value=Config(api_key="hm_test", api_url=API)):
        yield


def _file(path: str, text: str, **overrides) -> dict:
    data = text.encode("utf-8")
    entry = {
        "path": path,
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_type": "text/markdown",
        "content": text,
    }
    entry.update(overrides)
    return entry


def _skill(files: list[dict] | None, **overrides) -> dict:
    skill = {
        "name": "team-api",
        "skill_id": "sk_123",
        "version": "1.0.3",
        "sha256": "b" * 64,
        "content": SKILL_MD,
        "files": files,
    }
    skill.update(overrides)
    return {"skill": skill}


FILES = [
    _file("references/api.md", "# API\n\nGET /v1/things — ünïcode ok\n"),
    _file("examples/request.json", '{"q": 1}\n', content_type="application/json"),
]


def _tree(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in root.rglob("*") if p.is_file()}


def _install(skills_dir: Path, *extra: str):
    return runner.invoke(app, ["skill", "install", "--skill-id", "sk_123", "--dir", str(skills_dir), *extra])


# ── Success ────────────────────────────────────────────────────


@respx.mock
def test_install_writes_skill_md_and_supporting_files(cfg, tmp_path):
    route = respx.post(f"{BASE}/skills").respond(json=_skill(FILES))
    skills_dir = tmp_path / "skills"
    result = _install(skills_dir)
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content) == {
        "action": "get",
        "include_content": True,
        "skill_id": "sk_123",
    }
    target = skills_dir / "team-api"
    assert _tree(target) == {
        "SKILL.md": SKILL_MD,
        "references/api.md": FILES[0]["content"],
        "examples/request.json": FILES[1]["content"],
    }
    assert json.loads(result.stdout) == {
        "path": str(target.resolve()),
        "name": "team-api",
        "skill_id": "sk_123",
        "version": "1.0.3",
        "files": 3,
    }
    assert sorted(p.name for p in skills_dir.iterdir()) == ["team-api"]


@respx.mock
def test_install_by_name_with_no_supporting_files(cfg, tmp_path):
    route = respx.post(f"{BASE}/skills").respond(json=_skill([]))
    result = runner.invoke(app, ["skill", "install", "--name", "team-api", "--dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert json.loads(route.calls.last.request.content) == {
        "action": "get",
        "include_content": True,
        "name": "team-api",
    }
    assert _tree(tmp_path / "team-api") == {"SKILL.md": SKILL_MD}
    assert json.loads(result.stdout)["files"] == 1


# ── Existing directory ─────────────────────────────────────────


@respx.mock
def test_install_refuses_an_existing_directory_without_force(cfg, tmp_path):
    respx.post(f"{BASE}/skills").respond(json=_skill(FILES))
    existing = tmp_path / "team-api"
    existing.mkdir()
    (existing / "SKILL.md").write_text("old", encoding="utf-8")
    result = _install(tmp_path)
    assert result.exit_code == ExitCode.USAGE
    assert "--force" in result.output + result.stderr
    assert _tree(existing) == {"SKILL.md": "old"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["team-api"]


@respx.mock
def test_install_force_replaces_the_existing_directory(cfg, tmp_path):
    respx.post(f"{BASE}/skills").respond(json=_skill(FILES))
    existing = tmp_path / "team-api"
    (existing / "stale").mkdir(parents=True)
    (existing / "stale" / "gone.md").write_text("stale", encoding="utf-8")
    (existing / "SKILL.md").write_text("old", encoding="utf-8")
    result = _install(tmp_path, "--force")
    assert result.exit_code == 0, result.output
    assert _tree(existing) == {
        "SKILL.md": SKILL_MD,
        "references/api.md": FILES[0]["content"],
        "examples/request.json": FILES[1]["content"],
    }
    assert sorted(p.name for p in tmp_path.iterdir()) == ["team-api"]


@respx.mock
def test_install_force_refuses_to_replace_a_file(cfg, tmp_path):
    respx.post(f"{BASE}/skills").respond(json=_skill(FILES))
    (tmp_path / "team-api").write_text("not a dir", encoding="utf-8")
    result = _install(tmp_path, "--force")
    assert result.exit_code == ExitCode.USAGE
    assert (tmp_path / "team-api").read_text(encoding="utf-8") == "not a dir"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["team-api"]


# ── Rejected bundles write nothing ─────────────────────────────


@pytest.mark.parametrize(
    "files",
    [
        pytest.param([_file("../escape.md", "x")], id="parent-traversal"),
        pytest.param([_file("references/../../escape.md", "x")], id="nested-traversal"),
        pytest.param([_file("/etc/passwd", "x")], id="absolute"),
        pytest.param([_file("references\\api.md", "x")], id="backslash"),
        pytest.param([_file("references//api.md", "x")], id="empty-segment"),
        pytest.param([_file(".hidden/a.md", "x")], id="dot-segment"),
        pytest.param([_file("SKILL.md", "x")], id="skill-md"),
        pytest.param([_file("nested/skill.md", "x")], id="nested-skill-md"),
        pytest.param([_file("a.md", "x"), _file("A.md", "y")], id="duplicate-case-insensitive"),
        pytest.param([_file("a.md", "x"), _file("a.md", "x")], id="duplicate"),
        pytest.param([_file("ref", "x"), _file("ref/a.md", "y")], id="file-and-directory"),
        pytest.param([_file("a.md", "x", content=None)], id="missing-content"),
        pytest.param([_file("a.md", "x", sha256=None)], id="missing-sha"),
        pytest.param(["not-an-object"], id="non-object-entry"),
        pytest.param([{"path": "a.md"}], id="entry-without-fields"),
    ],
)
@respx.mock
def test_install_rejects_unsafe_or_malformed_files_and_writes_nothing(cfg, tmp_path, files):
    respx.post(f"{BASE}/skills").respond(json=_skill([FILES[0], *files]))
    skills_dir = tmp_path / "skills"
    result = _install(skills_dir)
    assert result.exit_code == ExitCode.ERROR, result.output
    assert not skills_dir.exists()
    assert not (tmp_path / "escape.md").exists()


@respx.mock
def test_install_rejects_a_sha256_mismatch_and_writes_nothing(cfg, tmp_path):
    tampered = _file("references/api.md", "original")
    tampered["content"] = "tampered"
    respx.post(f"{BASE}/skills").respond(json=_skill([FILES[1], tampered]))
    skills_dir = tmp_path / "skills"
    result = runner.invoke(app, ["--json", "skill", "install", "--skill-id", "sk_123", "--dir", str(skills_dir)])
    assert result.exit_code == ExitCode.ERROR
    assert json.loads(result.stderr)["error"] == "integrity_error"
    assert not skills_dir.exists()


@respx.mock
def test_install_rejects_a_size_mismatch(cfg, tmp_path):
    respx.post(f"{BASE}/skills").respond(json=_skill([_file("a.md", "abc", size_bytes=99)]))
    skills_dir = tmp_path / "skills"
    assert _install(skills_dir).exit_code == ExitCode.ERROR
    assert not skills_dir.exists()


@respx.mock
def test_install_rejects_an_unsafe_skill_name(cfg, tmp_path):
    respx.post(f"{BASE}/skills").respond(json=_skill(FILES, name="../team-api"))
    skills_dir = tmp_path / "skills"
    assert _install(skills_dir).exit_code == ExitCode.ERROR
    assert not skills_dir.exists()
    assert not (tmp_path / "team-api").exists()


@respx.mock
def test_install_refuses_a_built_in_skill(cfg, tmp_path):
    respx.post(f"{BASE}/skills").respond(json={"skill": {"name": "hypermemory", "variant": "general", "content": "x"}})
    result = runner.invoke(app, ["skill", "install", "--name", "hypermemory", "--dir", str(tmp_path / "s")])
    assert result.exit_code == ExitCode.USAGE
    assert not (tmp_path / "s").exists()


@respx.mock
def test_install_refuses_a_custom_skill_without_files_or_content(cfg, tmp_path):
    route = respx.post(f"{BASE}/skills")
    route.respond(json=_skill(None))
    assert _install(tmp_path / "s").exit_code == ExitCode.ERROR
    route.respond(json=_skill(FILES, content=None))
    assert _install(tmp_path / "s").exit_code == ExitCode.ERROR
    assert not (tmp_path / "s").exists()


def test_install_requires_skill_id_or_name(cfg, tmp_path):
    result = runner.invoke(app, ["skill", "install", "--dir", str(tmp_path)])
    assert result.exit_code == ExitCode.USAGE


@respx.mock
def test_install_failure_while_writing_leaves_no_partial_directory(cfg, tmp_path):
    respx.post(f"{BASE}/skills").respond(json=_skill(FILES))
    real_open = open

    def failing_open(file, mode="r", *args, **kwargs):
        if str(file).endswith("request.json"):
            raise OSError(28, "No space left on device")
        return real_open(file, mode, *args, **kwargs)

    with patch("builtins.open", failing_open):
        result = _install(tmp_path / "skills")
    assert result.exit_code == ExitCode.ERROR
    assert list((tmp_path / "skills").iterdir()) == []


# ── hm skill get --output ──────────────────────────────────────


@respx.mock
def test_get_output_refuses_a_skill_with_supporting_files(cfg, tmp_path):
    respx.post(f"{BASE}/skills").respond(json=_skill(FILES))
    out = tmp_path / "SKILL.md"
    result = runner.invoke(app, ["skill", "get", "--skill-id", "sk_123", "--output", str(out)])
    assert result.exit_code == ExitCode.USAGE
    assert "hm skill install" in result.output + result.stderr
    assert not out.exists()


@respx.mock
def test_get_output_still_writes_a_skill_without_supporting_files(cfg, tmp_path):
    respx.post(f"{BASE}/skills").respond(json=_skill([]))
    out = tmp_path / "SKILL.md"
    result = runner.invoke(app, ["skill", "get", "--skill-id", "sk_123", "--output", str(out)])
    assert result.exit_code == 0, result.output
    assert out.read_text(encoding="utf-8") == SKILL_MD
