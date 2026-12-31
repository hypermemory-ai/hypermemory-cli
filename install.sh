#!/bin/sh
# Installs HyperMemory for the AI agents on this computer, from nothing to a working setup:
#
#   1. installs the hm command, with uv and a Python of its own when the computer lacks them
#   2. signs you in, in your browser
#   3. sets up your agents: rules, hooks, skill and permissions (`hm setup`)
#   4. checks the result (`hm doctor`)
#   5. opens the page that sets up Claude's cloud sessions, once (`hm cloud setup`)
#
# Usage: curl -fsSL https://docs.hypermemory.io/install.sh | sh
#        curl -fsSL https://docs.hypermemory.io/install.sh | sh -s claude codex
#        sh install.sh [--verbose] [AGENT...]   agents as in `hm setup`; without one, every agent it finds
#        sh install.sh [--verbose] --hm-only    only the hm command, no agents
#
# It asks no questions: running it is the yes. What it did is a few lines, and everything with --verbose or
# when something fails. `hm install --update` runs it again for the agents that are set up.
# `hm uninstall` removes everything again.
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
stop() {
    printf '\nHyperMemory is not set up yet: %s\n' "$*" >&2
    exit 1
}

# Run a step. What it prints is only shown with --verbose, or when it fails.
quietly() {
    if [ "$verbose" = yes ]; then
        "$@" </dev/null
        return
    fi
    if "$@" </dev/null >"$log" 2>&1; then
        return 0
    fi
    cat "$log" >&2
    return 1
}

have() { command -v "$1" >/dev/null 2>&1; }

# Whether a person is at a terminal, also when this script itself arrives through a pipe. In a subshell: where there
# is no terminal, dash (the sh of Debian and Ubuntu) ends the whole script at the redirection, without a word.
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

# uv, the tool that installs hm and a Python for it. It leaves the system's Python alone.
install_uv() {
    have curl || stop "curl is needed to download uv. Install curl with your system's package manager and run this again."
    # Downloaded first, so a broken download is never run half.
    quietly curl -LsSf "$UV_INSTALLER" -o "$work/uv.sh" || stop "uv could not be downloaded from $UV_INSTALLER."
    quietly sh "$work/uv.sh" || stop "uv's installer failed; its message is above."
    # Where uv's installer puts it; new terminals find it through the shell profile it edits.
    PATH="${XDG_BIN_HOME:-$HOME/.local/bin}:$PATH"
    export PATH
    have uv || stop "uv was installed but is not on your PATH. Open a new terminal and run this again."
    say "Installed uv, which runs HyperMemory with a Python of its own."
}

# Everything runs from main, called on the last line: a download that breaks off runs nothing.
main() {
    verbose=no
    if [ "${1:-}" = "--verbose" ]; then
        verbose=yes
        shift
    fi
    if [ "$#" -eq 0 ]; then
        set -- all
    fi

    # ── 1. The hm command ────────────────────────────────────────────────────────

    case "$(uname -s)" in
        Darwin | Linux) ;;
        *) stop "the agent hooks need macOS or Linux. On Windows, install WSL (https://learn.microsoft.com/windows/wsl/install) and run this inside it." ;;
    esac
    say "Installing HyperMemory..."
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    log="$work/log"

    # uv is often installed in a folder that this terminal does not search.
    for dir in "${XDG_BIN_HOME:-$HOME/.local/bin}" "$HOME/.cargo/bin" /opt/homebrew/bin /usr/local/bin; do
        if ! have uv && [ -x "$dir/uv" ]; then
            PATH="$PATH:$dir"
            export PATH
        fi
    done
    python=$(find_python) || python=""
    installer="uv"
    if ! have uv; then
        if have pipx && [ -n "$python" ]; then
            installer="pipx"
        else
            install_uv
        fi
    fi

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
            quietly pipx uninstall "$PACKAGE" || stop "pipx could not remove the older $PACKAGE; its message is above."
        fi
        # A Python of its own, so that changes to the computer's Python never break hm.
        # --reinstall-package: also replaces an hm with the same version number but other contents.
        quietly env UV_PYTHON_PREFERENCE=only-managed uv tool install --force --upgrade --reinstall-package "$PACKAGE" \
            --python '>=3.10' "$PACKAGE" || stop "uv could not install $PACKAGE; its message is above."
        uv tool update-shell >/dev/null 2>&1 || true # checked below, whatever it did
    else
        quietly pipx install --force --python "$python" "$PACKAGE" || stop "pipx could not install $PACKAGE; its message is above."
        pipx ensurepath >/dev/null 2>&1 || true # checked below, whatever it did
    fi
    [ -x "$bin_dir/hm" ] || stop "$PACKAGE was installed, but there is no hm in $bin_dir."
    PATH="$bin_dir:$PATH"
    export PATH
    after=$("$bin_dir/hm" version 2>&1 | head -n 1)
    # Both installers fetch the newest hm, so an unchanged version means this one already was.
    if [ "$before" = "$after" ]; then
        say "You have the newest version, $after."
    elif [ -n "$before" ]; then
        say "Updated $before to $after."
    else
        say "Installed $after."
    fi
    quietly "$bin_dir/hm" terminal "$bin_dir" || stop "new terminals would not find this hm; the reason is above."

    # ── 2. Sign in ───────────────────────────────────────────────────────────────

    if ! "$bin_dir/hm" overview >/dev/null 2>&1 </dev/null; then
        has_tty || stop "nobody is here to sign in. Run \`hm login\` in a terminal, then run this again."
        "$bin_dir/hm" login </dev/tty || stop "sign in with \`hm login\`, then run this again."
    fi

    # ── 3. The agents ────────────────────────────────────────────────────────────

    if [ "$1" != "--hm-only" ]; then
        if [ "$verbose" = yes ]; then
            set -- --verbose "$@"
        fi
        # It says by itself, in a few lines, what the person should know.
        HYPERMEMORY_INSTALLER=1 "$bin_dir/hm" setup "$@" </dev/null || stop "\`hm setup $*\` failed; its message is above."
    fi

    # ── 4. Does it work? ─────────────────────────────────────────────────────────

    quietly "$bin_dir/hm" doctor || stop "fix what is marked FAIL above, then run \`hm doctor\` again."

    # ── 5. Claude's cloud sessions ───────────────────────────────────────────────

    # Opens one page, the first time only. HyperMemory works here whatever comes of it.
    if [ "$1" != "--hm-only" ] && has_tty; then
        "$bin_dir/hm" cloud setup --offer </dev/tty || say "Claude's cloud sessions are not set up. \`hm cloud setup\` tries again."
    fi

    case ":$path_before:" in
        *":$bin_dir:"*) ;;
        *) say "The hm command works in every terminal you open from now on." ;;
    esac
    if [ "$1" = "--hm-only" ]; then
        say "The hm command works. \`hm setup all\` sets up every agent it finds."
    else
        "$bin_dir/hm" next-steps || stop "the result could not be shown; the reason is above."
    fi
}

main "$@"
