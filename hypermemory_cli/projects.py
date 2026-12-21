"""Per-project organization bindings: whose organization memory recall includes in a project.

A user who belongs to several HyperMemory organizations binds each project to one of
them (or to none) with `hm org use`. `hm recall` and the prompt hook send the bound
organization_id with every recall. The bindings are per user and live next to the
CLI config, in ~/.config/hypermemory/projects.json:

    {"version": 1,
     "projects": {"/abs/project/root": {"organization_id": "<id or none>", "name": "<org name or empty>"}}}

A project is the git repository that encloses the working directory, keyed by its main
working tree so that every worktree of one repository shares the binding (a bare or
submodule repository is keyed by its git directory), or the directory itself outside a
git repository (symlinks resolved in all cases). The file is
validated strictly on every read: a malformed file is an error that names it, never
silently treated as empty.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ExitCode, HyperMemoryError

FILE_NAME = "projects.json"
FORMAT_VERSION = 1
NO_ORGANIZATION = "none"
# git rev-parse answers in milliseconds; the bound keeps the 15 s hook budget (git + recall).
GIT_TIMEOUT = 2.0

_ROOT_KEYS = {"version", "projects"}
_BINDING_KEYS = {"organization_id", "name"}


@dataclass(frozen=True)
class Binding:
    """One project's choice: an organization id, or NO_ORGANIZATION (personal memory only)."""

    organization_id: str
    name: str

    @property
    def excluded(self) -> bool:
        return self.organization_id == NO_ORGANIZATION

    def as_json(self) -> dict[str, str]:
        return {"organization_id": self.organization_id, "name": self.name}


def bindings_path() -> Path:
    from . import config

    return Path(config.CONFIG_DIR) / FILE_NAME


def project_root(cwd: Path | None = None) -> Path:
    """The project of `cwd` (default: the process cwd), symlinks resolved.

    Inside git: the repository's main working tree, the parent of the shared git directory
    (`--git-common-dir`) when that is a `.git` directory, so linked worktrees share it;
    otherwise (a bare or submodule repository) the git directory itself. Outside git: `cwd`.
    """
    start = (cwd or Path.cwd()).resolve()
    if not start.is_dir():
        raise HyperMemoryError(f"cannot find the project of {start}: not a directory", code="project_root_unavailable")
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=start,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
            # The "not a git repository" check below reads git's message, so keep it untranslated.
            env={**os.environ, "LC_ALL": "C"},
        )
    except FileNotFoundError:
        # No git executable: no repository can enclose the directory, so it is its own project.
        return start
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HyperMemoryError(
            f"cannot run git to find the project root of {start}: {exc}", code="project_root_unavailable"
        ) from exc
    if result.returncode == 0 and result.stdout.strip():
        common = Path(result.stdout.strip()).resolve()
        return common.parent if common.name == ".git" else common
    if "not a git repository" in result.stderr:
        return start
    raise HyperMemoryError(
        f"git could not determine the project root of {start}: {result.stderr.strip() or f'exit {result.returncode}'}",
        code="project_root_unavailable",
    )


def _invalid(path: Path, problem: str) -> HyperMemoryError:
    return HyperMemoryError(
        f"{path} {problem}; fix it, or delete it and choose again with `hm org use`",
        exit_code=ExitCode.ERROR,
        code="invalid_projects_file",
    )


def _parse_binding(path: Path, root: Any, value: Any) -> Binding:
    if not isinstance(root, str) or not Path(root).is_absolute():
        raise _invalid(path, f"has a project key that is not an absolute path: {root!r}")
    if not isinstance(value, dict) or set(value) != _BINDING_KEYS:
        raise _invalid(path, f'project {root!r} must be an object with exactly "organization_id" and "name"')
    organization_id, name = value["organization_id"], value["name"]
    if not isinstance(organization_id, str) or not organization_id.strip():
        raise _invalid(path, f"project {root!r} has an empty or non-string organization_id")
    if not isinstance(name, str):
        raise _invalid(path, f"project {root!r} has a non-string name")
    if organization_id == NO_ORGANIZATION and name:
        raise _invalid(path, f'project {root!r} is bound to "none" but names an organization ({name!r})')
    return Binding(organization_id=organization_id, name=name)


def load_bindings() -> dict[str, Binding]:
    """Every project binding; an absent file is no bindings, a malformed one raises."""
    path = bindings_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise _invalid(path, f"cannot be read ({exc.strerror or exc})") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise _invalid(path, f"is not valid JSON ({exc})") from exc
    if not isinstance(data, dict) or set(data) != _ROOT_KEYS:
        raise _invalid(path, 'must be a JSON object with exactly "version" and "projects"')
    if data["version"] != FORMAT_VERSION:
        raise _invalid(path, f"has version {data['version']!r}; this hm reads version {FORMAT_VERSION}")
    if not isinstance(data["projects"], dict):
        raise _invalid(path, 'has a "projects" value that is not an object')
    return {root: _parse_binding(path, root, value) for root, value in data["projects"].items()}


def _save(bindings: dict[str, Binding]) -> None:
    from .setup.fileops import atomic_write

    document = {
        "version": FORMAT_VERSION,
        "projects": {root: bindings[root].as_json() for root in sorted(bindings)},
    }
    atomic_write(bindings_path(), json.dumps(document, indent=2) + "\n", mode=0o600)


def binding_for(root: Path) -> Binding | None:
    return load_bindings().get(str(root))


def bind(root: Path, binding: Binding) -> None:
    bindings = load_bindings()
    bindings[str(root)] = binding
    _save(bindings)


def clear(root: Path) -> bool:
    """Remove the project's binding; False when it had none."""
    bindings = load_bindings()
    if bindings.pop(str(root), None) is None:
        return False
    _save(bindings)
    return True
