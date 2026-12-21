"""The hypermemory-cli skill: bundled with the CLI, replaced by a newer server copy when one exists.

The skill documents the hm commands, so it ships inside the package and is versioned
with the CLI that implements them. The server's `cli` skill variant can lag behind a
CLI release until the next server deploy; a server copy
is therefore used only when its version is strictly higher than the bundled one, and
it is cached locally so hooks never wait on the network for it.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from importlib import resources
from typing import Any

from .. import __version__
from ..config import Config
from . import api
from .fileops import atomic_write
from .paths import SKILL_NAME, SKILL_VARIANT, skill_cache_path

BUNDLED_RESOURCE = "hypermemory-cli-skill.md"
_VERSION_LINE = re.compile(r"^version:\s*['\"]?([^\s'\"]+)", re.M)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def version_key(version: str) -> tuple[int, ...] | None:
    """A comparable key for a dotted numeric version, or None when it is not one."""
    parts = version.strip().split(".")
    if not parts or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def is_newer(candidate: str, baseline: str) -> bool:
    """True only when both versions are dotted numbers and `candidate` is strictly higher."""
    a, b = version_key(candidate), version_key(baseline)
    return a is not None and b is not None and a > b


def _frontmatter_version(content: str) -> re.Match[str] | None:
    if not content.startswith("---\n"):
        return None
    end = content.find("\n---\n", 3)
    return _VERSION_LINE.search(content[4:end]) if end != -1 else None


def bundled() -> dict[str, Any]:
    """The skill shipped in this hypermemory-cli package (raises OSError if the package is damaged)."""
    content = resources.files("hypermemory_cli").joinpath("data", BUNDLED_RESOURCE).read_text(encoding="utf-8")
    match = _frontmatter_version(content)
    if match is None:
        raise OSError(f"bundled {BUNDLED_RESOURCE} has no version in its front matter")
    return {
        "variant": SKILL_VARIANT,
        "name": SKILL_NAME,
        "version": match.group(1),
        "content": content,
        "sha256": _sha256(content),
        "source": "bundled",
        "cli_version": __version__,
    }


def load_cached() -> dict[str, Any] | None:
    """The cached server skill, or None when absent or corrupt."""
    path = skill_cache_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    content, version = data.get("content"), data.get("version")
    if not isinstance(content, str) or not content.strip() or not isinstance(version, str):
        return None
    if data.get("sha256") != _sha256(content):
        return None
    return data


def save_cache(skill: dict[str, Any]) -> dict[str, Any]:
    entry = {
        "variant": SKILL_VARIANT,
        "name": skill.get("name"),
        "version": skill["version"],
        "content": skill["content"],
        "sha256": _sha256(skill["content"]),
        "source": "server",
        "fetched_at": time.time(),
    }
    atomic_write(skill_cache_path(), json.dumps(entry, indent=2) + "\n")
    return entry


def clear_cache() -> bool:
    path = skill_cache_path()
    if not path.exists():
        return False
    path.unlink()
    return True


def effective() -> dict[str, Any]:
    """The skill to install and inject: the cached server copy if it is newer, else the bundled one."""
    own = bundled()
    cached = load_cached()
    if cached is not None and is_newer(cached["version"], own["version"]):
        return cached
    return own


def refresh(cfg: Config, *, timeout: float) -> tuple[dict[str, Any], str]:
    """Ask the server for its `cli` skill; cache it only when it is newer than the bundled skill.

    Returns (effective skill, what happened). Raises api.ApiError when the server
    cannot be asked; the bundled skill stays usable in that case.
    """
    own = bundled()
    server = api.skill_get(cfg, SKILL_VARIANT, timeout=timeout)
    if is_newer(server["version"], own["version"]):
        entry = save_cache(server)
        return entry, f"server skill v{entry['version']} is newer than bundled v{own['version']}; cached it"
    clear_cache()
    return own, (
        f"bundled skill v{own['version']} (hypermemory-cli {__version__}); "
        f"server skill v{server['version']} is not newer"
    )
