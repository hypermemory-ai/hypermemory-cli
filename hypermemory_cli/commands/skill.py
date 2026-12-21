"""Skill catalog commands."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

import typer

from .. import output as output_mode
from . import HyperMemoryError, _client, _out, app

skill_app = typer.Typer(
    name="skill",
    help="Retrieve current HyperMemory agent skills.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(skill_app)


_NAME_HELP = "Optional exact skill name, e.g. hyper-cleanup or one of your published agent skills."
_SKILL_ID_HELP = "skill_id of one of your published agent skills (from `hm skill list`)."
_VARIANT_HELP = (
    "Built-in skill variant: general (also openai, chatgpt, gpt, codex, claude-code), project, "
    "cursor, cli, memorize-full-chat. Server default: general (or --name/--skill-id when given)."
)


def _emit_skill(data: dict, *, raw: bool, output: Path | None) -> None:
    skill = data.get("skill", {})
    content = skill.get("content")
    if output is not None:
        files = skill.get("files")
        if isinstance(files, list) and files:
            selector = f"--skill-id {skill['skill_id']}" if isinstance(skill.get("skill_id"), str) else "--skill-id ID"
            raise typer.BadParameter(
                f"this skill has {len(files)} supporting file(s) besides SKILL.md, so --output would write an "
                f"incomplete skill; install the whole directory with `hm skill install {selector} --dir DIR`.",
                param_hint="--output",
            )
        if not isinstance(content, str):
            raise typer.BadParameter("No skill content returned; use a command that includes content.")
        output.write_text(content, encoding="utf-8")
        typer.echo(str(output))
        return
    if raw:
        if not isinstance(content, str):
            raise typer.BadParameter("No skill content returned; use a command that includes content.")
        typer.echo(content, nl=False)
        return
    _out(data)


@skill_app.command("list")
def list_skills(
    name: Annotated[str | None, typer.Option("--name", help=_NAME_HELP)] = None,
    include_content: Annotated[
        bool | None,
        typer.Option("--content/--no-content", help="Include each skill's markdown (default: no).", show_default=False),
    ] = None,
) -> None:
    """List the built-in skill variants and your published agent skills."""
    _out(_client().skills_list(name=name, include_content=include_content))


@skill_app.command("get")
def get_skill(
    variant: Annotated[str | None, typer.Option("--variant", "-v", help=_VARIANT_HELP)] = None,
    name: Annotated[str | None, typer.Option("--name", help=_NAME_HELP)] = None,
    include_content: Annotated[bool, typer.Option("--content/--no-content", help="Include the skill markdown.")] = True,
    skill_id: Annotated[str | None, typer.Option("--skill-id", help=_SKILL_ID_HELP)] = None,
    raw: Annotated[bool, typer.Option("--raw", help="Print only skill markdown/text content.")] = False,
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Write skill content to this path.")] = None,
) -> None:
    """Get one skill variant."""
    _emit_skill(
        _client().skill_get(variant=variant, name=name, include_content=include_content, skill_id=skill_id),
        raw=raw,
        output=output,
    )


@skill_app.command("check")
def check_skill(
    current_version: Annotated[str, typer.Option("--current-version", help="Currently installed skill version.")],
    variant: Annotated[str | None, typer.Option("--variant", "-v", help=_VARIANT_HELP)] = None,
    name: Annotated[str | None, typer.Option("--name", help=_NAME_HELP)] = None,
    include_content: Annotated[
        bool | None,
        typer.Option("--content/--no-content", help="Include the latest skill markdown.", show_default=False),
    ] = None,
    skill_id: Annotated[str | None, typer.Option("--skill-id", help=_SKILL_ID_HELP)] = None,
    raw: Annotated[bool, typer.Option("--raw", help="Print only returned skill content.")] = False,
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Write returned skill content to this path.")
    ] = None,
) -> None:
    """Check whether a skill variant has an update."""
    _emit_skill(
        _client().skill_check(
            variant=variant,
            current_version=current_version,
            name=name,
            include_content=include_content,
            skill_id=skill_id,
        ),
        raw=raw,
        output=output,
    )


# ── hm skill install ───────────────────────────────────────────

_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SKILL_FILE = "SKILL.md"


@dataclass(frozen=True)
class _BundleFile:
    path: PurePosixPath
    data: bytes


def _invalid(message: str, body: Any = None) -> HyperMemoryError:
    return HyperMemoryError(message, code="invalid_response", body=body)


def _segment_ok(segment: str) -> bool:
    return segment not in (".", "..") and _SEGMENT.fullmatch(segment) is not None


def _check_path(raw: Any) -> PurePosixPath:
    """A supporting file path from the server, accepted only if it is a safe relative POSIX path."""
    if not isinstance(raw, str) or not raw:
        raise _invalid(f"skill file has an invalid path {raw!r}")
    if raw.startswith("/") or "\\" in raw:
        raise _invalid(f"skill file path {raw!r} is not a relative POSIX path")
    segments = raw.split("/")
    if not all(_segment_ok(segment) for segment in segments):
        raise _invalid(f"skill file path {raw!r} has an empty, '..' or disallowed segment")
    if segments[-1].casefold() == _SKILL_FILE.casefold():
        raise _invalid(f"skill file path {raw!r} would overwrite SKILL.md")
    return PurePosixPath(raw)


def _check_file(entry: Any) -> _BundleFile:
    """One `files` entry: safe path, string content whose bytes match its sha256 (and size)."""
    if not isinstance(entry, dict):
        raise _invalid("skill file entry is not an object", body=entry)
    path = _check_path(entry.get("path"))
    content = entry.get("content")
    if not isinstance(content, str):
        raise _invalid(f"skill file {path} has no content")
    data = content.encode("utf-8")
    expected_sha = entry.get("sha256")
    if not isinstance(expected_sha, str) or not expected_sha:
        raise _invalid(f"skill file {path} has no sha256")
    if hashlib.sha256(data).hexdigest() != expected_sha.lower():
        raise HyperMemoryError(f"skill file {path} does not match its sha256", code="integrity_error")
    size = entry.get("size_bytes")
    if isinstance(size, int) and size != len(data):
        raise HyperMemoryError(
            f"skill file {path} is {len(data)} bytes, the server reports {size}", code="integrity_error"
        )
    return _BundleFile(path=path, data=data)


def _check_bundle(raw_files: list) -> list[_BundleFile]:
    """Validate every supporting file before anything is written; reject collisions on case-insensitive disks."""
    files = [_check_file(entry) for entry in raw_files]
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()
    for item in files:
        key = str(item.path).casefold()
        if key in seen_files:
            raise _invalid(f"skill file path {item.path} appears more than once (case-insensitively)")
        seen_files.add(key)
        seen_dirs.update(str(parent).casefold() for parent in item.path.parents if str(parent) != ".")
    clashes = sorted(seen_files & seen_dirs)
    if clashes:
        raise _invalid(f"skill file path {clashes[0]} is both a file and a directory")
    return files


def _custom_skill(data: Any) -> tuple[dict, str, list[_BundleFile]]:
    """The custom skill in a `get` answer, its directory name and its validated supporting files."""
    skill = data.get("skill") if isinstance(data, dict) else None
    if not isinstance(skill, dict) or not isinstance(skill.get("skill_id"), str):
        raise typer.BadParameter(
            "only published agent skills (with a skill_id) can be installed; built-in variants have no "
            "skill directory, use `hm skill get --raw` for them."
        )
    name = skill.get("name")
    if not isinstance(name, str) or not _segment_ok(name):
        raise _invalid(f"skill name {name!r} is not a valid directory name")
    if not isinstance(skill.get("content"), str):
        raise _invalid(f"skill {name} was returned without its SKILL.md content")
    raw_files = skill.get("files")
    if not isinstance(raw_files, list):
        raise _invalid(f"skill {name} was returned without its supporting file list")
    return skill, name, _check_bundle(raw_files)


def _write_tree(root: Path, skill_md: bytes, files: list[_BundleFile]) -> None:
    resolved_root = root.resolve()
    (root / _SKILL_FILE).write_bytes(skill_md)
    for item in files:
        target = root.joinpath(*item.path.parts)
        if not target.resolve().is_relative_to(resolved_root):
            raise _invalid(f"skill file path {item.path} resolves outside the skill directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "xb") as handle:
            handle.write(item.data)


def _refuse_existing(target: Path, *, force: bool) -> None:
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise typer.BadParameter(f"{target} exists and is not a directory; remove it first.", param_hint="--dir")
    if target.exists() and not force:
        raise typer.BadParameter(f"{target} already exists; pass --force to replace it.", param_hint="--dir")


def _move_into_place(staged: Path, target: Path, *, force: bool) -> None:
    """Rename the staged tree onto `target`; with --force the old directory is swapped out and removed."""
    _refuse_existing(target, force=force)
    if not target.exists():
        os.rename(staged, target)
        return
    holder = Path(tempfile.mkdtemp(prefix=f".{target.name}.", suffix=".old", dir=target.parent))
    old = holder / target.name
    os.rename(target, old)
    try:
        os.rename(staged, target)
    except OSError:
        os.rename(old, target)
        holder.rmdir()
        raise
    try:
        shutil.rmtree(holder)
    except OSError as exc:
        raise HyperMemoryError(
            f"installed {target}, but the replaced copy could not be removed from {holder}: {exc.strerror or exc}",
            code="io_error",
        ) from exc


def _install(parent: Path, slug: str, skill_md: bytes, files: list[_BundleFile], *, force: bool) -> Path:
    target = parent / slug
    _refuse_existing(target, force=force)
    try:
        parent.mkdir(parents=True, exist_ok=True)
        staged = Path(tempfile.mkdtemp(prefix=f".{slug}.", suffix=".tmp", dir=parent))
    except OSError as exc:
        raise HyperMemoryError(f"cannot create a directory in {parent}: {exc.strerror}", code="io_error") from exc
    try:
        _write_tree(staged, skill_md, files)
        _move_into_place(staged, target, force=force)
    except OSError as exc:
        shutil.rmtree(staged, ignore_errors=True)
        detail = exc.strerror or str(exc)
        raise HyperMemoryError(f"cannot install the skill into {target}: {detail}", code="io_error") from exc
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise
    return target


def _print_installed(result: dict) -> None:
    output_mode.info(
        f"[green]Installed[/green] {result['name']} {result.get('version') or ''} "
        f"({result['files']} files) to {result['path']}"
    )
    typer.echo(result["path"])


@skill_app.command("install")
def install_skill(
    directory: Annotated[
        Path,
        typer.Option(
            "--dir",
            help="Parent directory, e.g. ~/.claude/skills; the skill is written to DIR/<name>/.",
            file_okay=False,
        ),
    ],
    skill_id: Annotated[str | None, typer.Option("--skill-id", help=_SKILL_ID_HELP)] = None,
    name: Annotated[str | None, typer.Option("--name", help=_NAME_HELP)] = None,
    force: Annotated[bool, typer.Option("--force", help="Replace an existing DIR/<name>/ directory.")] = False,
) -> None:
    """Install one of your published agent skills as a skill directory (SKILL.md plus its supporting files)."""
    if skill_id is None and name is None:
        raise typer.BadParameter("give --skill-id or --name.", param_hint="--skill-id / --name")
    data = _client().skill_get(include_content=True, skill_id=skill_id, name=name)
    skill, slug, files = _custom_skill(data)
    target = _install(directory, slug, skill["content"].encode("utf-8"), files, force=force)
    result = {
        "path": str(target.resolve()),
        "name": slug,
        "skill_id": skill["skill_id"],
        "version": skill.get("version"),
        "files": len(files) + 1,
    }
    _out(result, human=_print_installed)
