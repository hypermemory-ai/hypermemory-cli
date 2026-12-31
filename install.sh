#!/bin/sh
# Installs HyperMemory for the AI agents on this computer, from nothing to a working setup:
#
#   1. checks what is needed and says how to get what is missing
#   2. installs the hm command, with a Python of its own when the computer has none it can use
#   3. signs you in
#   4. sets up your agents: rules, hooks, skill and permissions (`hm setup`)
#   5. checks the result (`hm doctor`)
#   6. offers to set up Claude's cloud sessions too (`hm cloud setup`)
#
# Usage: curl -fsSL https://docs.hypermemory.io/install.sh | sh
#        curl -fsSL https://docs.hypermemory.io/install.sh | sh -s claude codex
#        sh install.sh [AGENT...]     agents as in `hm setup`; without one, every agent it finds
#        sh install.sh --hm-only      only the hm command, no agents
#
# It asks before it installs anything besides HyperMemory itself. `hm install --update`
# runs it again for the agents that are set up. `hm uninstall` removes everything again.
#
# The address serves a copy of this file; maintainers publish it there after a change here.

set -eu

# To tell at the end whether new terminals are needed to find hm.
path_before="$PATH"

PACKAGE="hypermemory-cli"
UV_INSTALLER="https://astral.sh/uv/install.sh"
# Checked by the Python it names: the oldest version hypermemory-cli runs on.
PYTHON_OK='import sys; sys.exit(sys.version_info < (3, 10))'

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
stop() {
    printf '\nHyperMemory is not set up yet: %s\n' "$*" >&2
    exit 1
}

# Yes or no from the person at the terminal; also when this script itself arrives through a pipe.
# Nobody there to answer counts as no.
ask() {
    if ! has_tty; then
        return 1
    fi
    printf '%s [y/N] ' "$1" >/dev/tty
    read -r answer </dev/tty || return 1
    case "$answer" in
        y | Y | yes | Yes | YES) return 0 ;;
        *) return 1 ;;
    esac
}

have() { command -v "$1" >/dev/null 2>&1; }

# Whether a person is at a terminal. In a subshell: where there is no terminal, dash (the sh of Debian and
# Ubuntu) ends the whole script at the redirection, without a word.
has_tty() { (: </dev/tty) 2>/dev/null; }

# The first Python on PATH that can run hm.
find_python() {
    for name in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python; do
        if have "$name" && "$name" -c "$PYTHON_OK" >/dev/null 2>&1; then
            command -v "$name"
            return 0
        fi
    done
    return 1
}

# Everything runs from main, called on the last line: a download that breaks off runs nothing.
main() {
    # ── 1. What is needed ────────────────────────────────────────────────────────

    step "Checking this computer"
    case "$(uname -s)" in
        Darwin) say "ok       macOS" ;;
        Linux) say "ok       Linux" ;;
        *) stop "the agent hooks need macOS or Linux. On Windows, install WSL (https://learn.microsoft.com/windows/wsl/install) and run this inside it." ;;
    esac

    python=$(find_python) || python=""
    if [ -n "$python" ]; then
        say "ok       Python ($("$python" --version 2>&1))"
    elif have python3; then
        say "note     $(python3 --version 2>&1) is too old for hm, so hm gets a newer one of its own"
    else
        say "note     no Python found, so hm gets one of its own"
    fi

    # uv is often installed in a folder that this terminal does not search.
    for dir in "${XDG_BIN_HOME:-$HOME/.local/bin}" "$HOME/.cargo/bin" /opt/homebrew/bin /usr/local/bin; do
        if ! have uv && [ -x "$dir/uv" ]; then
            PATH="$PATH:$dir"
            export PATH
        fi
    done
    if have uv; then
        installer="uv"
        say "ok       uv installs hm, with a Python of its own"
    elif have pipx && [ -n "$python" ]; then
        installer="pipx"
        say "ok       pipx installs hm"
    else
        say "missing  uv, the tool that installs hm and a Python for it. It leaves the system's Python alone."
        have curl || stop "curl is needed to download uv. Install curl with your system's package manager and run this again."
        if ask "Install uv from $UV_INSTALLER?"; then
            # Downloaded first, so a broken download is never run half.
            script=$(mktemp)
            trap 'rm -f "$script"' EXIT
            curl -LsSf "$UV_INSTALLER" -o "$script" || stop "uv could not be downloaded from $UV_INSTALLER."
            sh "$script" || stop "uv's installer failed; its message is above."
            # Where uv's installer puts it; new terminals find it through the shell profile it edits.
            PATH="${XDG_BIN_HOME:-$HOME/.local/bin}:$PATH"
            export PATH
            have uv || stop "uv was installed but is not on your PATH. Open a new terminal and run this again."
            installer="uv"
        else
            stop "install uv yourself, then run this again:

    curl -LsSf $UV_INSTALLER | sh"
        fi
    fi

    # ── 2. The hm command ────────────────────────────────────────────────────────

    step "Installing $PACKAGE"
    if [ "$installer" = "uv" ]; then
        bin_dir=$(uv tool dir --bin)
    else
        bin_dir=$(pipx environment --value PIPX_BIN_DIR)
    fi
    # The version already here, if hm is, so the end of this step can say what changed.
    before=""
    if [ -x "$bin_dir/hm" ] && grep -q hypermemory_cli "$bin_dir/hm"; then
        before=$("$bin_dir/hm" version 2>/dev/null | head -n 1)
    fi
    if [ "$installer" = "uv" ]; then
        # An hm already in that folder is replaced when it is ours, and left alone when it is another program.
        if [ -e "$bin_dir/hm" ] && ! grep -q hypermemory_cli "$bin_dir/hm"; then
            stop "another program is already called hm: $bin_dir/hm. Rename or remove it, then run this again."
        fi
        if have pipx && pipx list --short 2>/dev/null | grep -q "^$PACKAGE "; then
            pipx uninstall "$PACKAGE" || stop "pipx could not remove the older $PACKAGE; its message is above."
        fi
        # A Python of its own, so that changes to the computer's Python never break hm.
        # --reinstall-package: also replaces an hm with the same version number but other contents.
        UV_PYTHON_PREFERENCE=only-managed uv tool install --force --upgrade --reinstall-package "$PACKAGE" \
            --python '>=3.10' "$PACKAGE" || stop "uv could not install $PACKAGE; its message is above."
        uv tool update-shell >/dev/null 2>&1 || true # checked below, whatever it did
    else
        pipx install --force --python "$python" "$PACKAGE" || stop "pipx could not install $PACKAGE; its message is above."
        pipx ensurepath >/dev/null 2>&1 || true # checked below, whatever it did
    fi
    [ -x "$bin_dir/hm" ] || stop "$PACKAGE was installed, but there is no hm in $bin_dir."
    PATH="$bin_dir:$PATH"
    export PATH
    after=$("$bin_dir/hm" version 2>&1 | head -n 1)
    # Both installers fetch the newest hm, so an unchanged version means this one already was.
    if [ "$before" = "$after" ]; then
        say "ok       $after is already the newest version"
    elif [ -n "$before" ]; then
        say "ok       updated $before to $after"
    else
        say "ok       $after"
    fi
    "$bin_dir/hm" terminal "$bin_dir" || stop "new terminals would not find this hm; the reason is above."

    # ── 3. Sign in ───────────────────────────────────────────────────────────────

    step "Signing in"
    if "$bin_dir/hm" overview >/dev/null 2>&1; then
        say "ok       already signed in"
    elif has_tty; then
        "$bin_dir/hm" login </dev/tty || stop "sign in with \`hm login\`, then run this again."
    else
        stop "nobody is here to sign in. Run \`hm login\` in a terminal, then run this again."
    fi

    # ── 4. The agents ────────────────────────────────────────────────────────────

    step "Setting up your agents"
    if [ "$#" -eq 0 ]; then
        set -- all
    fi
    if [ "$1" = "--hm-only" ]; then
        say "skipped  no agent is set up for all your projects. \`hm setup all\` sets up every agent it finds."
    # Setup asks before it replaces the HyperMemory plugin in Claude or Codex. The answer comes from the terminal,
    # also when this script itself arrives through a pipe.
    elif has_tty; then
        HYPERMEMORY_INSTALLER=1 "$bin_dir/hm" setup "$@" </dev/tty || stop "\`hm setup $*\` failed; its message is above."
    else
        HYPERMEMORY_INSTALLER=1 "$bin_dir/hm" setup "$@" || stop "\`hm setup $*\` failed; its message is above."
    fi

    # ── 5. Does it work? ─────────────────────────────────────────────────────────

    step "Checking the result"
    "$bin_dir/hm" doctor || stop "fix what is marked FAIL above, then run \`hm doctor\` again."

    # ── 6. Claude's cloud sessions ───────────────────────────────────────────────

    # Asks once, and only a person at a terminal. HyperMemory works here whatever comes of it.
    if [ "$1" != "--hm-only" ] && has_tty; then
        "$bin_dir/hm" cloud setup --offer </dev/tty ||
            say "note     Claude's cloud sessions are not set up. \`hm cloud setup\` tries again."
    fi

    say ""
    case ":$path_before:" in
        *":$bin_dir:"*) say "HyperMemory is set up." ;;
        *) say "HyperMemory is set up. This terminal does not find hm yet; new ones do." ;;
    esac
    "$bin_dir/hm" next-steps || stop "the next steps could not be shown; the reason is above."
}

main "$@"
