"""Secret storage in the OS keyring (macOS Keychain, Windows Credential
Locker, Secret Service on Linux) via the `keyring` package.

Every function degrades to "unavailable" instead of raising: when no usable
keyring backend exists (headless Linux, containers) or the backend errors,
the caller falls back to the 0600 config file. Set
``HYPERMEMORY_NO_KEYRING=1`` to always use the config file.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

SERVICE = "hypermemory-cli"
SECRET_FIELDS = ("api_key", "access_token", "refresh_token")


def _keyring() -> Any | None:
    """The `keyring` module when a usable backend is configured, else None."""
    if os.environ.get("HYPERMEMORY_NO_KEYRING", "").strip().lower() in ("1", "true", "yes"):
        return None
    try:
        import keyring
        from keyring.backends import fail
    except Exception as exc:  # keyring missing or its import failed
        logger.debug("keyring_unavailable: %s", exc)
        return None
    try:
        backend = keyring.get_keyring()
    except Exception as exc:
        logger.debug("keyring_backend_failed: %s", exc)
        return None
    if isinstance(backend, fail.Keyring):
        return None
    try:
        if float(backend.priority) <= 0:
            return None
    except Exception:
        return None
    return keyring


def available() -> bool:
    return _keyring() is not None


def get_secret(field: str) -> str:
    """The stored secret for `field`, or "" when absent or unreadable."""
    kr = _keyring()
    if kr is None:
        return ""
    try:
        return kr.get_password(SERVICE, field) or ""
    except Exception as exc:
        logger.debug("keyring_get_failed: %s", exc)
        return ""


def set_secrets(values: dict[str, str]) -> bool:
    """Store every non-empty value and delete every empty one.

    Returns False (and stores nothing further) on the first backend failure,
    so the caller can fall back to the config file.
    """
    kr = _keyring()
    if kr is None:
        return False
    try:
        for field, value in values.items():
            if value:
                kr.set_password(SERVICE, field, value)
            else:
                _delete(kr, field)
    except Exception as exc:
        logger.debug("keyring_set_failed: %s", exc)
        return False
    return True


def _delete(kr: Any, field: str) -> None:
    from keyring.errors import PasswordDeleteError

    with contextlib.suppress(PasswordDeleteError):
        kr.delete_password(SERVICE, field)
