# Native Windows installer. Run in PowerShell: irm <installer-url> | iex
param(
    [string[]]$Agent = @(),
    [switch]$HmOnly
)

function Install-HyperMemory {
    $ErrorActionPreference = 'Stop'

    function Invoke-Checked([string]$Program, [string[]]$CommandArgs) {
        & $Program @CommandArgs
        if ($LASTEXITCODE -ne 0) { throw "$Program failed with exit code $LASTEXITCODE" }
    }

    function Find-Uv {
        $command = Get-Command uv.exe -ErrorAction SilentlyContinue
        if ($command) { return $command.Source }
        $directories = @($env:UV_UNMANAGED_INSTALL, $env:UV_INSTALL_DIR,
            (Join-Path $env:USERPROFILE '.local\bin'), (Join-Path $env:USERPROFILE '.cargo\bin'))
        foreach ($directory in $directories) {
            if ($directory) {
                $candidate = Join-Path $directory 'uv.exe'
                if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
            }
        }
        return $null
    }

    Write-Host "`n== Checking this computer"
    $uv = Find-Uv
    if (-not $uv) {
        # Running this installer is the yes: uv brings a Python of its own and leaves the system's alone.
        Write-Host 'Installing uv, which runs HyperMemory with a Python of its own.'
        $uvScript = Join-Path ([IO.Path]::GetTempPath()) ("hypermemory-uv-" + [guid]::NewGuid() + '.ps1')
        try {
            Invoke-WebRequest -UseBasicParsing -Uri 'https://astral.sh/uv/install.ps1' -OutFile $uvScript
            if ((Get-Item -LiteralPath $uvScript).Length -lt 1000) { throw 'The uv installer download was incomplete.' }
            $powerShell = Join-Path $PSHOME 'powershell.exe'
            if (-not (Test-Path -LiteralPath $powerShell)) { $powerShell = (Get-Command powershell.exe).Source }
            # A PowerShell 7 host can pass its module path to Windows PowerShell 5.
            # Prefer Windows PowerShell's own modules in this child process.
            $previousModulePath = $env:PSModulePath
            try {
                $windowsModules = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\Modules'
                $env:PSModulePath = "$windowsModules;$previousModulePath"
                Invoke-Checked $powerShell @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', $uvScript)
            } finally {
                $env:PSModulePath = $previousModulePath
            }
        } finally {
            Remove-Item -LiteralPath $uvScript -ErrorAction SilentlyContinue
        }
        $uv = Find-Uv
        if (-not $uv) { throw 'uv installed but could not be found. Open a new PowerShell window and run this again.' }
    }
    Write-Host "ok       uv: $uv"

    $scripts = (& $uv tool dir --bin | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $scripts) { throw 'Could not determine the uv tool bin directory.' }
    $hm = Join-Path $scripts 'hm.exe'
    if (Test-Path -LiteralPath $hm) {
        $bytes = [IO.File]::ReadAllBytes($hm)
        if (-not [Text.Encoding]::GetEncoding(28591).GetString($bytes).Contains('hypermemory_cli')) {
            throw "Another program already exists at $hm; move it aside before installing HyperMemory."
        }
    }

    Write-Host "`n== Installing HyperMemory and its Python"
    $previousPreference = $env:UV_PYTHON_PREFERENCE
    try {
        $env:UV_PYTHON_PREFERENCE = 'only-managed'
        Invoke-Checked $uv @('tool', 'install', '--force', '--upgrade', '--reinstall-package',
            'hypermemory-cli', '--python', '>=3.10', 'hypermemory-cli')
    } finally {
        $env:UV_PYTHON_PREFERENCE = $previousPreference
    }
    if (-not (Test-Path -LiteralPath $hm -PathType Leaf)) { throw "uv did not install $hm" }

    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $entries = @($userPath -split ';' | Where-Object { $_ })
    $uvDirectory = Split-Path -Parent $uv
    $remaining = @($entries | Where-Object {
        $_.TrimEnd('\') -ine $scripts.TrimEnd('\') -and $_.TrimEnd('\') -ine $uvDirectory.TrimEnd('\')
    })
    $newPath = (@($scripts, $uvDirectory) + $remaining) -join ';'
    if ($newPath -ne $userPath) {
        [Environment]::SetEnvironmentVariable('Path', $newPath, 'User')
    }
    $env:Path = "$scripts;$uvDirectory;$env:Path"
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    foreach ($directory in @($machinePath -split ';' | Where-Object { $_ })) {
        $expanded = [Environment]::ExpandEnvironmentVariables($directory.Trim('"'))
        try { $otherHm = [IO.Path]::Combine($expanded, 'hm.exe') } catch { continue }
        if ((Test-Path -LiteralPath $otherHm -PathType Leaf) -and $otherHm -ine $hm) {
            Write-Warning "Another hm is earlier on the machine PATH ($otherHm). New terminals may use it instead of $hm."
            break
        }
    }

    Write-Host "`n== Signing in"
    # A failed overview is expected for a new user. Windows PowerShell turns
    # redirected native stderr into error records even when checking an exit code.
    try {
        $ErrorActionPreference = 'Continue'
        & $hm overview *> $null
        $overviewExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = 'Stop'
    }
    if ($overviewExit -ne 0) { Invoke-Checked $hm @('login') } else { Write-Host 'ok       already signed in' }

    Write-Host "`n== Setting up agents"
    if ($HmOnly) {
        Write-Host 'skipped  agent setup; run hm setup all to add agents later.'
    } else {
        if ($Agent.Count -eq 0) { $Agent = @('all') }
        $previousInstaller = $env:HYPERMEMORY_INSTALLER
        try {
            $env:HYPERMEMORY_INSTALLER = '1'
            Invoke-Checked $hm (@('setup') + $Agent)
        } finally {
            $env:HYPERMEMORY_INSTALLER = $previousInstaller
        }
    }

    Write-Host "`n== Checking the result"
    Invoke-Checked $hm @('doctor')
    # Opens one page, the first time only. HyperMemory works here whatever comes of it.
    if (-not $HmOnly) {
        & $hm cloud setup --offer
        if ($LASTEXITCODE -ne 0) { Write-Host "Claude's cloud sessions are not set up. hm cloud setup tries again." }
    }
    Write-Host ''
    Write-Host 'New PowerShell windows will find hm.'
    if (-not $HmOnly) { Invoke-Checked $hm @('next-steps') }
}

# Keeping the work inside a function means a truncated download does not partially install it.
Install-HyperMemory
