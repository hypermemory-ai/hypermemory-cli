"""Run package-manager operations after the Windows hm launcher has exited."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

from .paths import SetupError, hm_config_dir


def start(commands: list[list[str]], *, env: dict[str, str] | None = None, parent: int | None = None) -> Path:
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
    payload = json.dumps({"commands": commands, "env": env or {}, "parent": wait_for, "log": str(log)})
    encoded_payload = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    script = r'''
$ErrorActionPreference = 'Stop'
$data = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('PAYLOAD')) | ConvertFrom-Json
try {
    Wait-Process -Id $data.parent -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    foreach ($property in $data.env.PSObject.Properties) { [Environment]::SetEnvironmentVariable($property.Name, [string]$property.Value, 'Process') }
    Set-Content -LiteralPath $data.log -Value 'HyperMemory lifecycle operation started.' -Encoding utf8
    foreach ($item in $data.commands) {
        $parts = @($item)
        $exe = [string]$parts[0]
        $argv = @($parts | Select-Object -Skip 1)
        # Windows PowerShell can wrap native stderr as an error record, even on success.
        $ErrorActionPreference = 'Continue'
        & $exe @argv 2>&1 | Out-File -LiteralPath $data.log -Encoding utf8 -Append
        $exitCode = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($exitCode -ne 0) { throw "Command failed with exit code ${exitCode}: $exe" }
    }
    Add-Content -LiteralPath $data.log -Value 'HyperMemory lifecycle operation completed.' -Encoding utf8
} catch {
    Add-Content -LiteralPath $data.log -Value ("HyperMemory lifecycle operation failed: " + $_.Exception.Message) -Encoding utf8
    exit 1
}
'''.replace("PAYLOAD", encoded_payload)
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    try:
        subprocess.Popen(
            [shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            close_fds=True,
        )
    except OSError as exc:
        raise SetupError(f"could not start the Windows lifecycle helper: {exc}") from exc
    return log
