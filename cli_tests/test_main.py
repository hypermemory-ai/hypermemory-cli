"""Tests for CLI commands using Typer's CliRunner."""

from __future__ import annotations

import json
from unittest.mock import patch

from typer.testing import CliRunner

from hypermemory_cli.config import Config
from hypermemory_cli.main import app

runner = CliRunner()


def _mock_config(**overrides) -> Config:
    defaults = {"api_key": "hm_test_key_1234", "api_url": "https://api.example.com"}
    defaults.update(overrides)
    return Config(**defaults)


def _mock_client_method(method_name: str, return_value: dict):
    """Patch a HyperMemoryClient method to return a fixed value."""
    return patch(
        f"hypermemory_cli.main.HyperMemoryClient.{method_name}",
        return_value=return_value,
    )


class TestOverview:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_overview_outputs_json(self, mock_cfg):
        expected = {"total_nodes": 42}
        with _mock_client_method("overview", expected):
            result = runner.invoke(app, ["overview"])
        assert result.exit_code == 0
        assert json.loads(result.stdout) == expected


class TestRecall:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_recall_outputs_results(self, mock_cfg):
        expected = {"nodes": [{"key": "fact_test"}]}
        with _mock_client_method("recall", expected):
            result = runner.invoke(app, ["recall", "test query"])
        assert result.exit_code == 0
        data = json.loads(result.stdout)
        assert data["nodes"][0]["key"] == "fact_test"


class TestStore:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_store_basic(self, mock_cfg):
        expected = {"status": "created", "key": "fact_test"}
        with _mock_client_method("store", expected):
            result = runner.invoke(
                app,
                [
                    "store",
                    "fact_test",
                    "A test fact",
                    "--type",
                    "fact",
                ],
            )
        assert result.exit_code == 0
        assert json.loads(result.stdout)["key"] == "fact_test"

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_store_with_data(self, mock_cfg):
        expected = {"status": "created", "key": "tech_redis"}
        with _mock_client_method("store", expected):
            result = runner.invoke(
                app,
                [
                    "store",
                    "tech_redis",
                    "Redis cache",
                    "--type",
                    "technology",
                    "--data",
                    '{"version": "7.2"}',
                ],
            )
        assert result.exit_code == 0

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_store_missing_type_fails(self, mock_cfg):
        result = runner.invoke(app, ["store", "fact_test", "desc"])
        assert result.exit_code != 0


class TestUpdate:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_update_description(self, mock_cfg):
        expected = {"status": "updated"}
        with _mock_client_method("update", expected):
            result = runner.invoke(
                app,
                [
                    "update",
                    "fact_test",
                    "--desc",
                    "New description",
                ],
            )
        assert result.exit_code == 0
        assert json.loads(result.stdout)["status"] == "updated"


class TestForget:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_forget_basic(self, mock_cfg):
        expected = {"status": "deleted"}
        with _mock_client_method("forget", expected):
            result = runner.invoke(app, ["forget", "fact_test"])
        assert result.exit_code == 0

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_forget_cascade(self, mock_cfg):
        expected = {"status": "deleted", "edges_removed": 3}
        with _mock_client_method("forget", expected):
            result = runner.invoke(app, ["forget", "fact_test"])
        assert result.exit_code == 0
        assert json.loads(result.stdout)["edges_removed"] == 3


class TestIngest:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_ingest_with_context(self, mock_cfg):
        expected = {"nodes_created": 2}
        with _mock_client_method("ingest", expected):
            result = runner.invoke(
                app,
                [
                    "ingest",
                    "Alice and Bob use Redis",
                    "--context",
                    "standup",
                ],
            )
        assert result.exit_code == 0
        assert json.loads(result.stdout)["nodes_created"] == 2


class TestFind:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_find_default_depth(self, mock_cfg):
        expected = {"root": "person_alice", "nodes": []}
        with _mock_client_method("find_related", expected):
            result = runner.invoke(app, ["find", "person_alice"])
        assert result.exit_code == 0
        assert json.loads(result.stdout)["root"] == "person_alice"

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_find_with_depth(self, mock_cfg):
        expected = {"root": "person_alice", "nodes": [{"key": "tech_redis"}]}
        with _mock_client_method("find_related", expected):
            result = runner.invoke(app, ["find", "person_alice", "--depth", "3"])
        assert result.exit_code == 0


class TestNodes:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_nodes_basic(self, mock_cfg):
        expected = {"nodes": {"fact_a": {"node": {"key": "fact_a"}}}, "missing": [], "count": 1}
        with _mock_client_method("get_nodes", expected) as mock_get:
            result = runner.invoke(app, ["nodes", "fact_a", "fact_b"])
        assert result.exit_code == 0
        assert json.loads(result.stdout)["count"] == 1
        mock_get.assert_called_once_with(
            ["fact_a", "fact_b"],
            include_relationships=True,
            include_duplicates=True,
            relationship_detail=None,
            participant_limit=None,
            include_enrichment_history=None,
            include_session_relationships=None,
            organization_id=None,
        )

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_nodes_flags(self, mock_cfg):
        expected = {"nodes": {}, "missing": ["fact_a"], "count": 0}
        with _mock_client_method("get_nodes", expected) as mock_get:
            result = runner.invoke(
                app, ["nodes", "fact_a", "--no-relationships", "--no-duplicates", "--org", " org_1 "]
            )
        assert result.exit_code == 0
        mock_get.assert_called_once_with(
            ["fact_a"],
            include_relationships=False,
            include_duplicates=False,
            relationship_detail=None,
            participant_limit=None,
            include_enrichment_history=None,
            include_session_relationships=None,
            organization_id="org_1",
        )

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_nodes_refuses_a_blank_org(self, mock_cfg):
        with _mock_client_method("get_nodes", {}) as mock_get:
            result = runner.invoke(app, ["nodes", "fact_a", "--org", " "])
        assert result.exit_code != 0
        mock_get.assert_not_called()


class TestRelate:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_relate(self, mock_cfg):
        expected = {"status": "ok", "created": 1}
        with _mock_client_method("add_relationships", expected):
            result = runner.invoke(
                app,
                [
                    "relate",
                    "--from",
                    "person_alice",
                    "--to",
                    "decision_jwt",
                    "--rel",
                    "Alice drove JWT decision",
                ],
            )
        assert result.exit_code == 0
        assert json.loads(result.stdout)["created"] == 1


class TestHealth:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_health(self, mock_cfg):
        expected = {"status": "healthy"}
        with _mock_client_method("health", expected):
            result = runner.invoke(app, ["health"])
        assert result.exit_code == 0
        assert json.loads(result.stdout)["status"] == "healthy"


class TestSkill:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_skill_list_outputs_json(self, mock_cfg):
        expected = {"catalog_version": "0.5.5", "skills": [{"variant": "general"}]}
        with _mock_client_method("skills_list", expected):
            result = runner.invoke(app, ["skill", "list"])
        assert result.exit_code == 0
        assert json.loads(result.stdout)["skills"][0]["variant"] == "general"

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_skill_get_outputs_json(self, mock_cfg):
        expected = {"skill": {"variant": "openai", "content": "skill text"}}
        with _mock_client_method("skill_get", expected):
            result = runner.invoke(app, ["skill", "get", "--variant", "openai"])
        assert result.exit_code == 0
        assert json.loads(result.stdout)["skill"]["variant"] == "openai"

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_skill_get_raw_outputs_content(self, mock_cfg):
        expected = {"skill": {"variant": "legal", "content": "legal skill text"}}
        with _mock_client_method("skill_get", expected):
            result = runner.invoke(app, ["skill", "get", "--variant", "legal", "--raw"])
        assert result.exit_code == 0
        assert result.stdout == "legal skill text"

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_skill_get_output_writes_file(self, mock_cfg, tmp_path):
        expected = {"skill": {"variant": "marketing", "content": "marketing skill text"}}
        dest = tmp_path / "skill.md"
        with _mock_client_method("skill_get", expected):
            result = runner.invoke(app, ["skill", "get", "--variant", "marketing", "--output", str(dest)])
        assert result.exit_code == 0
        assert dest.read_text(encoding="utf-8") == "marketing skill text"

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_skill_check_outputs_json(self, mock_cfg):
        expected = {"update_available": True, "latest_version": "0.5.5", "skill": {"variant": "general"}}
        with _mock_client_method("skill_check", expected):
            result = runner.invoke(app, ["skill", "check", "--current-version", "0.5.4"])
        assert result.exit_code == 0
        assert json.loads(result.stdout)["update_available"] is True


class TestVersion:
    def test_version_prints(self):
        result = runner.invoke(app, ["version"])
        assert result.exit_code == 0
        assert "hm" in result.stdout


class TestConfig:
    @patch("hypermemory_cli.main.load_config", return_value=_mock_config())
    def test_config_show(self, mock_cfg):
        result = runner.invoke(app, ["config"])
        assert result.exit_code == 0
        data = json.loads(result.stdout)
        assert data["auth_type"] == "api_key"
        assert "api_url" in data

    @patch("hypermemory_cli.main.load_config", return_value=_mock_config(api_key="", access_token="oauth_tok"))
    def test_config_show_oauth(self, mock_cfg):
        result = runner.invoke(app, ["config"])
        assert result.exit_code == 0
        data = json.loads(result.stdout)
        assert data["auth_type"] == "oauth"
