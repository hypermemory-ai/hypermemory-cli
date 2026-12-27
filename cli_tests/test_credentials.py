"""Credential storage: OS keyring when usable, 0600 config file otherwise,
and pre-2.1 config files keep working."""

from __future__ import annotations

import json
import os
import stat
from unittest.mock import patch

import keyring
import pytest
from keyring.backends import fail

from hypermemory_cli import config as config_module
from hypermemory_cli import credentials
from hypermemory_cli.auth import refresh_session
from hypermemory_cli.config import (
    _load_config_file,
    clear_tokens,
    credential_store,
    load_config,
    load_stored,
    save_config,
)


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_keyring_store_keeps_secrets_out_of_the_file(memory_keyring):
    store = save_config(api_key="hm_k", api_url="https://a.io", access_token="at", refresh_token="rt", client_id="c1")
    assert store == "keyring"
    data = _load_config_file()
    assert data == {"api_url": "https://a.io", "client_id": "c1", "credential_store": "keyring"}
    assert memory_keyring.store == {
        ("hypermemory-cli", "api_key"): "hm_k",
        ("hypermemory-cli", "access_token"): "at",
        ("hypermemory-cli", "refresh_token"): "rt",
    }
    cfg = load_config()
    assert (cfg.api_key, cfg.access_token, cfg.refresh_token, cfg.client_id) == ("hm_k", "at", "rt", "c1")
    assert credential_store() == "keyring"
    if os.name != "nt":
        assert _mode(config_module.CONFIG_FILE) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="Windows requires explicit plaintext opt-in")
def test_file_fallback_without_a_keyring_backend():
    keyring.set_keyring(fail.Keyring())
    store = save_config(api_key="hm_k", api_url="https://a.io", access_token="at")
    assert store == "file"
    data = _load_config_file()
    assert data["api_key"] == "hm_k"
    assert data["access_token"] == "at"
    assert data["credential_store"] == "file"
    assert _mode(config_module.CONFIG_FILE) == 0o600
    assert _mode(config_module.CONFIG_DIR) == 0o700
    assert load_config().api_key == "hm_k"
    assert credential_store() == "file"


def test_no_keyring_env_forces_the_file(memory_keyring, monkeypatch):
    monkeypatch.setenv("HYPERMEMORY_NO_KEYRING", "1")
    assert save_config(api_key="hm_k", api_url="https://a.io") == "file"
    assert memory_keyring.store == {}
    assert _load_config_file()["api_key"] == "hm_k"


@pytest.mark.skipif(os.name == "nt", reason="Windows requires explicit plaintext opt-in")
def test_keyring_write_failure_falls_back_to_the_file(memory_keyring):
    with patch.object(memory_keyring, "set_password", side_effect=keyring.errors.KeyringError("locked")):
        assert save_config(api_key="hm_k", api_url="https://a.io") == "file"
    assert _load_config_file()["api_key"] == "hm_k"
    assert load_config().api_key == "hm_k"


def test_keyring_read_failure_is_not_a_crash(memory_keyring):
    save_config(api_key="hm_k", api_url="https://a.io")
    with (
        patch.object(memory_keyring, "get_password", side_effect=keyring.errors.KeyringError("locked")),
        pytest.raises(Exception, match="No credentials found"),
    ):
        load_config()


def test_pre_2_1_plaintext_config_keeps_working(memory_keyring):
    config_module.CONFIG_DIR.mkdir(parents=True)
    config_module.CONFIG_FILE.write_text(
        json.dumps(
            {
                "api_url": "https://api.hypermemory.io",
                "access_token": "legacy_at",
                "refresh_token": "legacy_rt",
                "client_id": "cid",
            }
        )
    )
    cfg = load_config()
    assert cfg.access_token == "legacy_at"
    assert cfg.refresh_token == "legacy_rt"
    assert credential_store() == "file"


def test_legacy_config_migrates_to_keyring_on_refresh(memory_keyring):
    config_module.CONFIG_DIR.mkdir(parents=True)
    config_module.CONFIG_FILE.write_text(
        json.dumps(
            {"api_url": "https://api.example.com", "access_token": "old", "refresh_token": "rt", "client_id": "c"}
        )
    )

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"access_token": "new", "refresh_token": "rt2"}

    with patch("hypermemory_cli.auth.httpx.post", return_value=_Resp()) as post:
        assert refresh_session() == "new"
    assert post.call_args.kwargs["json"]["refresh_token"] == "rt"
    assert post.call_args.args[0] == "https://api.example.com/token"
    data = _load_config_file()
    assert "access_token" not in data and "refresh_token" not in data
    assert memory_keyring.store[("hypermemory-cli", "access_token")] == "new"
    assert load_stored()["refresh_token"] == "rt2"


def test_env_vars_override_stored_values(memory_keyring, monkeypatch):
    save_config(api_key="hm_stored", api_url="https://stored.io")
    monkeypatch.setenv("HYPERMEMORY_API_KEY", "hm_env")
    monkeypatch.setenv("HYPERMEMORY_API_URL", "https://env.io/")
    cfg = load_config()
    assert cfg.api_key == "hm_env"
    assert cfg.api_url == "https://env.io"


def test_env_key_works_without_any_config():
    import os

    os.environ["HYPERMEMORY_API_KEY"] = "hm_env_only"
    try:
        assert load_config().api_key == "hm_env_only"
    finally:
        del os.environ["HYPERMEMORY_API_KEY"]


def test_clear_tokens_removes_oauth_from_keyring_and_keeps_api_key(memory_keyring):
    save_config(api_key="hm_k", api_url="https://a.io", access_token="at", refresh_token="rt", client_id="c")
    clear_tokens()
    assert memory_keyring.store == {("hypermemory-cli", "api_key"): "hm_k"}
    data = _load_config_file()
    assert "client_id" not in data
    assert data["api_url"] == "https://a.io"


@pytest.mark.skipif(os.name == "nt", reason="Windows requires explicit plaintext opt-in")
def test_clear_tokens_on_legacy_file_removes_plaintext_tokens():
    keyring.set_keyring(fail.Keyring())
    config_module.CONFIG_DIR.mkdir(parents=True)
    config_module.CONFIG_FILE.write_text(json.dumps({"api_url": "https://a.io", "access_token": "at", "api_key": "k"}))
    clear_tokens()
    data = _load_config_file()
    assert "access_token" not in data
    assert data["api_key"] == "k"


def test_available_reflects_backend(memory_keyring):
    assert credentials.available()
    keyring.set_keyring(fail.Keyring())
    assert not credentials.available()
