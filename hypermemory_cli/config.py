"""Configuration loading for HyperMemory CLI.

Priority:
  1. $HYPERMEMORY_API_KEY / $HYPERMEMORY_API_URL  (env vars)
  2. Stored credentials: the OS keyring when the config file says
     ``"credential_store": "keyring"``, else plaintext secrets in
     ~/.config/hypermemory/config.json (mode 0600). Config files written by
     earlier releases (secrets in the file) keep working unchanged.
  3. Defaults (api_url only)
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from . import credentials
from .errors import ExitCode, HyperMemoryError

logger = logging.getLogger(__name__)

DEFAULT_API_URL = "https://api.hypermemory.io"
CONFIG_DIR = Path.home() / ".config" / "hypermemory"
CONFIG_FILE = CONFIG_DIR / "config.json"

STORE_KEYRING = "keyring"
STORE_FILE = "file"


@dataclass
class Config:
    api_key: str = ""
    api_url: str = DEFAULT_API_URL
    access_token: str = ""
    refresh_token: str = ""
    client_id: str = ""

    @property
    def auth_header(self) -> str:
        """Return the token to use in Authorization: Bearer <token>."""
        if self.api_key:
            return self.api_key
        if self.access_token:
            return self.access_token
        return ""

    def masked_key(self) -> str:
        key = self.api_key or self.access_token
        if not key:
            return "(none)"
        if len(key) <= 8:
            return "***"
        return key[:6] + "..." + key[-4:]


def _load_config_file() -> dict:
    """The raw config file contents (no keyring lookup)."""
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            logger.debug("config_file_load_failed: %s", exc)
    return {}


def load_stored() -> dict:
    """The stored configuration with secrets resolved from wherever they live.

    A secret in the file wins (pre-2.1 configs and the file fallback); a
    secret absent from the file is read from the keyring when the file names
    the keyring as its credential store. Environment variables are not
    applied here.
    """
    stored = _load_config_file()
    if stored.get("credential_store") == STORE_KEYRING:
        for field in credentials.SECRET_FIELDS:
            if not stored.get(field):
                value = credentials.get_secret(field)
                if value:
                    stored[field] = value
    return stored


def resolve_api_url(stored: dict | None = None) -> str:
    """$HYPERMEMORY_API_URL, else the stored api_url, else the default."""
    if stored is None:
        stored = _load_config_file()
    url = os.environ.get("HYPERMEMORY_API_URL") or stored.get("api_url") or DEFAULT_API_URL
    return url.rstrip("/")


def credential_store() -> str:
    """Where saved secrets live: "keyring", "file", or "none"."""
    stored = _load_config_file()
    if any(stored.get(field) for field in credentials.SECRET_FIELDS):
        return STORE_FILE
    if stored.get("credential_store") == STORE_KEYRING:
        return STORE_KEYRING
    return "none"


def load_config() -> Config:
    stored = load_stored()

    api_key = os.environ.get("HYPERMEMORY_API_KEY") or stored.get("api_key", "")
    api_url = resolve_api_url(stored)
    access_token = stored.get("access_token", "")
    refresh_token = stored.get("refresh_token", "")
    client_id = stored.get("client_id", "")

    if not api_key and not access_token:
        raise HyperMemoryError(
            "No credentials found. Run `hm login` (browser) or `hm login --api-key`, or set $HYPERMEMORY_API_KEY.",
            exit_code=ExitCode.AUTH,
            code="no_credentials",
        )

    return Config(
        api_key=api_key,
        api_url=api_url,
        access_token=access_token,
        refresh_token=refresh_token,
        client_id=client_id,
    )


def _write_private(data: dict) -> None:
    """Write the config file with owner-only permissions (0600, dir 0700)."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError as exc:
        logger.debug("config_dir_chmod_failed: %s", exc)
    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG_FILE)


def save_config(
    api_key: str = "",
    api_url: str = DEFAULT_API_URL,
    access_token: str = "",
    refresh_token: str = "",
    client_id: str = "",
) -> str:
    """Persist the full credential set; returns the store used ("keyring"/"file").

    Secrets go to the OS keyring when one is usable; the file then keeps only
    the non-secret fields. Otherwise the secrets are written to the 0600
    config file. An empty secret is removed from both stores.
    """
    secrets = {"api_key": api_key, "access_token": access_token, "refresh_token": refresh_token}
    data: dict = {"api_url": api_url}
    if client_id:
        data["client_id"] = client_id
    if credentials.set_secrets(secrets):
        data["credential_store"] = STORE_KEYRING
        _write_private(data)
        return STORE_KEYRING
    no_keyring = os.environ.get("HYPERMEMORY_NO_KEYRING", "").strip().lower() in ("1", "true", "yes")
    if os.name == "nt" and any(secrets.values()) and not no_keyring:
        raise HyperMemoryError(
            "Windows credential storage is unavailable. Restore the system keyring, or explicitly set "
            "HYPERMEMORY_NO_KEYRING=1 to store credentials as plaintext in the config file.",
            exit_code=ExitCode.AUTH,
            code="credential_store_unavailable",
        )
    data["credential_store"] = STORE_FILE
    data.update({field: value for field, value in secrets.items() if value})
    _write_private(data)
    return STORE_FILE


def clear_tokens() -> None:
    """Remove OAuth tokens (file and keyring); keep the API key if present."""
    stored = load_stored()
    save_config(
        api_key=stored.get("api_key", ""),
        api_url=stored.get("api_url", DEFAULT_API_URL),
    )


def forget() -> bool:
    """Remove every credential and setting hm stores; False when the keyring would not let go of its part."""
    in_keyring = _load_config_file().get("credential_store") == STORE_KEYRING
    cleared = credentials.set_secrets(dict.fromkeys(credentials.SECRET_FIELDS, ""))
    if in_keyring and not cleared:
        return False
    CONFIG_FILE.unlink(missing_ok=True)
    return True
