# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27", "keyring>=25", "twine==7.0.0"]
# ///
"""Publish hypermemory-cli to PyPI with one command.

    uv run scripts/release.py            publish the version in pyproject.toml
    uv run scripts/release.py --check    do every step except the tag and the upload

The PyPI token is checked first, in about a second, so a refused token never costs a full test run. In a terminal
the command asks for a new token with a hidden prompt, checks it, and saves it in the system keychain. That is the
only place the token is read from: not the environment, not ~/.pypirc, and never an argument or a log line.

A failed release is safe to run again. Once the tag exists, every run builds from that tag, and a file that is
already on PyPI is skipped.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import keyring
import tomllib

PROJECT = "hypermemory-cli"
UPLOAD_URL = "https://upload.pypi.org/legacy/"  # also the keychain service name, which twine looks up by itself
INDEX_URL = "https://pypi.org"
TOKEN_USER = "__token__"  # the fixed user name PyPI expects with a token
TOKEN_PAGE = "https://pypi.org/manage/account/token/"
REPO = Path(__file__).resolve().parent.parent
PUBLISH_WAIT_SECONDS = 300  # how long a new version may take to appear on PyPI


class ReleaseError(Exception):
    """A release cannot go on; the message says why and what to do."""


def step(text: str) -> None:
    """Print one progress line at once, so a long step shows what it is doing."""
    print(f"==> {text}", flush=True)


def run(*command: str, cwd: Path = REPO) -> None:
    """Run a command with its output shown, and stop the release when it fails."""
    # PyPI credentials from the environment are dropped, so an old token there can never win over the keychain.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TWINE_", "UV_PUBLISH_")) and k != "VIRTUAL_ENV"}
    if subprocess.run(command, cwd=cwd, env=env, check=False).returncode:
        raise ReleaseError(f"this step failed: {' '.join(command)}")


def git(*args: str, repo: Path = REPO) -> str:
    """Return the output of a git command, or an empty string when git says no."""
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False).stdout.strip()


def token_accepted(token: str) -> bool:
    """Ask PyPI whether it accepts the token, without uploading anything.

    PyPI checks the token before it reads the form. An empty form therefore gives 403 for a refused token and 400
    for an accepted one. Any other answer says nothing about the token, so it stops the release.
    """
    reply = httpx.post(
        UPLOAD_URL, data={":action": "file_upload", "protocol_version": "1"}, auth=(TOKEN_USER, token), timeout=30
    )
    if reply.status_code == 400:
        return True
    if reply.status_code == 403:
        return False
    raise ReleaseError(f"PyPI answered {reply.status_code} to the token check. Try again later.")


def ensure_token() -> None:
    """Make sure the keychain holds a token that PyPI accepts; ask a person in the terminal when it does not."""
    saved = keyring.get_password(UPLOAD_URL, TOKEN_USER)
    if saved and token_accepted(saved):
        return
    problem = "PyPI refuses the token in the keychain" if saved else "the keychain holds no PyPI token"
    if not sys.stdin.isatty():
        raise ReleaseError(f"{problem}. Run this command in a terminal to save a new one.")
    print(f"\n{problem}. Create one at {TOKEN_PAGE} with the scope 'Project: {PROJECT}'.")
    token = getpass.getpass("Paste the new token here (it stays hidden), then press Return: ").strip()
    if not token.startswith("pypi-"):
        raise ReleaseError("that is not a PyPI token: it must start with 'pypi-'. Nothing was saved.")
    if not token_accepted(token):
        raise ReleaseError("PyPI refuses that token too. Nothing was saved.")
    keyring.set_password(UPLOAD_URL, TOKEN_USER, token)
    if keyring.get_password(UPLOAD_URL, TOKEN_USER) != token:
        raise ReleaseError("the keychain did not keep the new token.")
    print("PyPI accepts the token. It is saved in the keychain for the next releases.\n")


def published_files(version: str) -> dict[str, str]:
    """Return {file name: SHA-256} for a version on PyPI, empty when PyPI does not have it."""
    reply = httpx.get(f"{INDEX_URL}/pypi/{PROJECT}/{version}/json", timeout=30)
    if reply.status_code == 404:
        return {}
    reply.raise_for_status()
    return {item["filename"]: item["digests"]["sha256"] for item in reply.json()["urls"]}


def commit_to_release(tag: str, *, check_only: bool) -> str:
    """Return the commit to build: the one with this version's tag, otherwise the pushed tip of main."""
    git("fetch", "--quiet", "--tags", "origin")
    tagged = git("rev-list", "-n", "1", tag)
    if tagged:
        return tagged
    head = git("rev-parse", "HEAD")
    if check_only:
        return head
    if git("status", "--porcelain"):
        raise ReleaseError("there are uncommitted changes. Commit them first.")
    if head != git("rev-parse", "origin/main"):
        raise ReleaseError("this commit is not the tip of main on GitHub. Merge and push first.")
    return head


def build(commit: str, version: str, folder: Path) -> dict[str, Path]:
    """Test and build a clean copy of the commit. Returns {file name: path} for the two package files."""
    source = folder / "source"
    run("git", "clone", "--quiet", "--no-checkout", str(REPO), str(source))
    run("git", "checkout", "--quiet", commit, cwd=source)
    found = tomllib.loads((source / "pyproject.toml").read_text())["project"]["version"]
    if found != version:
        raise ReleaseError(f"the tag v{version} holds version {found}. Correct the tag or the version.")
    if f"## {version}\n" not in (source / "CHANGELOG.md").read_text():
        raise ReleaseError(f"CHANGELOG.md has no section for {version}.")
    step("Running the tests")
    run("uv", "run", "--quiet", "--extra", "dev", "python", "-m", "pytest", "cli_tests", "-q", cwd=source)
    step("Building and checking the package")
    run("uv", "build", "--quiet", "--out-dir", str(folder / "dist"), cwd=source)
    files = {path.name: path for path in (folder / "dist").iterdir() if path.suffix in {".whl", ".gz"}}
    if len(files) != 2:
        raise ReleaseError(f"expected a wheel and a source package, got {sorted(files)}.")
    run(sys.executable, "-m", "twine", "check", "--strict", *map(str, files.values()))
    return files


def upload(version: str, files: dict[str, Path]) -> None:
    """Upload the files PyPI does not have yet, so a release that broke off halfway can be finished.

    twine reads the token from the keychain itself, so it is never on a command line.
    """
    missing = [str(path) for name, path in files.items() if name not in published_files(version)]
    options = ["--non-interactive", "--disable-progress-bar", "--repository-url", UPLOAD_URL, "--username", TOKEN_USER]
    if missing:
        run(sys.executable, "-m", "twine", "upload", *options, *missing)


def confirm(version: str, files: dict[str, Path]) -> None:
    """Wait until PyPI serves exactly the files built here, then install the version from PyPI and start it."""
    expected = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()}
    deadline = time.monotonic() + PUBLISH_WAIT_SECONDS
    while (served := published_files(version)) != expected:
        if time.monotonic() > deadline:
            raise ReleaseError(f"PyPI does not serve the files built here. It serves: {sorted(served) or 'nothing'}.")
        time.sleep(5)
    # The index that installers read can lag behind, and a download can fail once, so the install is tried until the
    # same deadline. The version is already live here, and the message must not read like a failed release.
    while True:
        try:
            run("uvx", "--refresh", "--from", f"{PROJECT}=={version}", "hm", "--version")
            return
        except ReleaseError as problem:
            if time.monotonic() > deadline:
                raise ReleaseError(
                    f"{version} IS live on PyPI, but installing it from there failed: {problem}"
                ) from None
        time.sleep(5)


def release(*, check_only: bool) -> None:
    """Run every step of a release in order."""
    version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    tag = f"v{version}"
    step(f"Checking version {version} and the PyPI token")
    if len(published_files(version)) == 2:
        raise ReleaseError(f"{version} is already on PyPI. Raise the version in pyproject.toml first.")
    commit = commit_to_release(tag, check_only=check_only)
    ensure_token()
    with tempfile.TemporaryDirectory(prefix="hm-release-") as folder:
        files = build(commit, version, Path(folder))
        if check_only:
            step(f"Everything is ready to publish {version}. Nothing was uploaded.")
            return
        if not git("rev-list", "-n", "1", tag):
            run("git", "tag", tag, commit)
        # Pushing a tag GitHub already has changes nothing, and it repairs a run that stopped before the push.
        run("git", "push", "--quiet", "origin", f"refs/tags/{tag}")
        step("Uploading to PyPI")
        upload(version, files)
        step("Waiting for PyPI, then installing from it")
        confirm(version, files)
    step(f"{version} is live: {INDEX_URL}/project/{PROJECT}/{version}/")


def main() -> int:
    """Read the options, run the release, and turn a problem into one clear line."""
    parser = argparse.ArgumentParser(description="Publish hypermemory-cli to PyPI.")
    parser.add_argument("--check", action="store_true", help="do every step except the tag and the upload")
    try:
        release(check_only=parser.parse_args().check)
    except (ReleaseError, httpx.HTTPError, keyring.errors.KeyringError) as problem:
        print(f"Release stopped: {problem}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
