"""Tests for auth module — token refresh and PKCE generation."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from hypermemory_cli.auth import _generate_pkce, refresh_session
from hypermemory_cli.config import Config, _load_config_file, load_config, save_config
from hypermemory_cli.errors import ExitCode, HyperMemoryError


class TestPKCE:
    def test_generates_verifier_and_challenge(self):
        verifier, challenge = _generate_pkce()
        assert len(verifier) > 40
        assert len(challenge) > 20
        assert verifier != challenge

    def test_unique_each_time(self):
        v1, c1 = _generate_pkce()
        v2, c2 = _generate_pkce()
        assert v1 != v2
        assert c1 != c2


class TestRefreshSession:
    @patch("hypermemory_cli.auth.load_stored")
    @patch("hypermemory_cli.auth.save_config")
    def test_refresh_success(self, mock_save, mock_load_file):
        mock_load_file.return_value = {
            "refresh_token": "rt_old",
            "access_token": "at_old",
            "client_id": "cid_123",
            "api_url": "https://api.example.com",
        }

        def transport_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["grant_type"] == "refresh_token"
            assert body["refresh_token"] == "rt_old"
            return httpx.Response(
                200,
                json={
                    "access_token": "at_new",
                    "refresh_token": "rt_new",
                },
            )

        with patch("hypermemory_cli.auth.httpx.post") as mock_post:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "access_token": "at_new",
                "refresh_token": "rt_new",
            }
            mock_resp.raise_for_status = MagicMock()
            mock_post.return_value = mock_resp

            result = refresh_session()

        assert result == "at_new"
        mock_save.assert_called_once()
        call_kwargs = mock_save.call_args
        assert call_kwargs[1]["access_token"] == "at_new"
        assert call_kwargs[1]["refresh_token"] == "rt_new"

    @patch("hypermemory_cli.auth.load_stored")
    def test_refresh_no_refresh_token_returns_none(self, mock_load_file):
        mock_load_file.return_value = {"access_token": "at_old"}
        result = refresh_session()
        assert result is None

    @patch("hypermemory_cli.auth.load_stored")
    def test_refresh_network_error_returns_none(self, mock_load_file):
        mock_load_file.return_value = {
            "refresh_token": "rt_old",
            "client_id": "cid",
            "api_url": "https://api.example.com",
        }
        with patch("hypermemory_cli.auth.httpx.post", side_effect=httpx.ConnectError("fail")):
            result = refresh_session()
        assert result is None


class TestConfigFileOps:
    def test_save_and_load(self, tmp_path):
        config_file = tmp_path / "config.json"
        config_dir = tmp_path

        with (
            patch("hypermemory_cli.config.CONFIG_FILE", config_file),
            patch("hypermemory_cli.config.CONFIG_DIR", config_dir),
        ):
            save_config(
                api_key="hm_test_123",
                api_url="https://custom.api.io",
            )
            data = _load_config_file()
            # The secret lives in the keyring; the file keeps only the URL.
            assert "api_key" not in data
            assert data["api_url"] == "https://custom.api.io"
            assert data["credential_store"] == "keyring"
            assert load_config().api_key == "hm_test_123"

    def test_load_config_env_var_priority(self, tmp_path, monkeypatch):
        config_file = tmp_path / "config.json"
        config_dir = tmp_path
        config_file.write_text(json.dumps({"api_key": "file_key"}))

        monkeypatch.setenv("HYPERMEMORY_API_KEY", "env_key")

        with (
            patch("hypermemory_cli.config.CONFIG_FILE", config_file),
            patch("hypermemory_cli.config.CONFIG_DIR", config_dir),
        ):
            cfg = load_config()
            assert cfg.api_key == "env_key"

    def test_load_config_no_creds_exits(self, tmp_path, monkeypatch):
        config_file = tmp_path / "config.json"
        config_dir = tmp_path
        config_file.write_text("{}")

        monkeypatch.delenv("HYPERMEMORY_API_KEY", raising=False)

        with (
            patch("hypermemory_cli.config.CONFIG_FILE", config_file),
            patch("hypermemory_cli.config.CONFIG_DIR", config_dir),
            pytest.raises(HyperMemoryError) as excinfo,
        ):
            load_config()
        assert excinfo.value.exit_code == ExitCode.AUTH

    def test_masked_key(self):
        cfg = Config(api_key="hm_long_key_value_here")
        masked = cfg.masked_key()
        assert masked.startswith("hm_lon")
        assert masked.endswith("here")
        assert "..." in masked

    def test_masked_key_empty(self):
        cfg = Config()
        assert cfg.masked_key() == "(none)"

    def test_auth_header_api_key_priority(self):
        cfg = Config(api_key="hm_key", access_token="oauth_tok")
        assert cfg.auth_header == "hm_key"

    def test_auth_header_oauth_fallback(self):
        cfg = Config(access_token="oauth_tok")
        assert cfg.auth_header == "oauth_tok"
