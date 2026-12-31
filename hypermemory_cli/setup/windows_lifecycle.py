"""Run package-manager operations after the Windows hm launcher has exited."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .paths import SetupError, hm_config_dir


def start(
    commands: list[list[str]], *, env: dict[str, str] | None = None,
    parent: int | None = None, interactive: bool | None = None, update: bool = False,
) -> Path:
    """Schedule commands in order; output and failures are recorded in a log.

    PowerShell is independent of the Python environment being updated or removed.
    The command payload is JSON encoded, never interpolated into shell syntax.
    """
    shell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not shell:
        raise SetupError("PowerShell is required to update or remove hm on Windows")
    directory = hm_config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "windows-lifecycle.log"
    log.write_text("HyperMemory lifecycle operation queued.\n", encoding="utf-8")
    wait_for = parent or os.getpid()
    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    payload = json.dumps({
        "commands": commands, "env": env or {}, "parent": wait_for,
        "log": str(log), "interactive": interactive, "update": update,
    })
    encoded_payload = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    script = r'''
$ErrorActionPreference = 'Stop'
$succeeded = $false
$data = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('PAYLOAD')) | ConvertFrom-Json
function Write-Status([string]$message) {
    [Console]::WriteLine($message)
    # A user or another process can briefly have the log open on Windows.
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        try {
            Add-Content -LiteralPath $data.log -Value $message -Encoding utf8 -ErrorAction Stop
            return
        } catch {
            if ($attempt -eq 19) { throw }
            Start-Sleep -Milliseconds 50
        }
    }
}
try {
    Wait-Process -Id $data.parent -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    foreach ($property in $data.env.PSObject.Properties) { [Environment]::SetEnvironmentVariable($property.Name, [string]$property.Value, 'Process') }
    Write-Status 'HyperMemory lifecycle operation started.'
    [Console]::WriteLine('HyperMemory maintenance is running. Please wait...')
    $index = 0
    foreach ($item in $data.commands) {
        $parts = @($item)
        $exe = [string]$parts[0]
        $argv = @($parts | Select-Object -Skip 1)
        Write-Status ("Running " + $exe + " " + ($argv -join ' '))
        # Windows PowerShell can wrap native stderr as an error record, even on success.
        $ErrorActionPreference = 'Continue'
        $upToDate = $false
        if ($data.interactive -and -not ($data.update -and $index -eq 0)) {
            # Keep stdin and stdout attached to the console, so the person can follow it.
            & $exe @argv
        } else {
            & $exe @argv 2>&1 | ForEach-Object {
                $line = [string]$_
                if ($data.update -and $index -eq 0 -and $line -match '^Nothing to upgrade\s*$') { $upToDate = $true }
                Write-Status $line
            }
        }
        $exitCode = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($data.interactive) { Write-Status ("Command exited with code " + $exitCode) }
        if ($exitCode -ne 0) { throw "Command failed with exit code ${exitCode}: $exe" }
        if ($upToDate) { Write-Status 'HyperMemory CLI is already up to date.' }
        $index++
    }
    Write-Status 'HyperMemory lifecycle operation completed.'
    $succeeded = $true
} catch {
    Write-Status ("HyperMemory lifecycle operation failed: " + $_.Exception.Message)
} finally {
    if ($data.interactive) {
        if ($succeeded) {
            # Long enough to read the result; the log keeps all of it.
            [Console]::WriteLine("Done. This window closes by itself. The full log: $($data.log)")
            Start-Sleep -Seconds 10
        } else {
            # A failure stays on the screen until the person has seen it.
            [Console]::WriteLine("See $($data.log) for the full log. Press Enter to close this window.")
            [void][Console]::ReadLine()
        }
    }
}
'''.replace("PAYLOAD", encoded_payload)
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    args = [shell, "-NoProfile"]
    if not interactive:
        args.append("-NonInteractive")
    args.extend(["-EncodedCommand", encoded])
    try:
        subprocess.Popen(
            args,
            stdin=None if interactive else subprocess.DEVNULL,
            stdout=None if interactive else subprocess.DEVNULL,
            stderr=None if interactive else subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_CONSOLE if interactive else subprocess.CREATE_NO_WINDOW,
            close_fds=True,
        )
    except OSError as exc:
        raise SetupError(f"could not start the Windows lifecycle helper: {exc}") from exc
    return log
