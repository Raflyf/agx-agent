param(
    [switch]$NoPathUpdate
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$BinPath = Join-Path $RepoRoot "bin\agx"
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$LocalBin = Join-Path $HOME ".local\bin"
$ConfigDir = if ($env:AGX_HOME) { $env:AGX_HOME } else { Join-Path $HOME ".config\agx" }

function Find-SystemPython {
    foreach ($cand in @("python", "py")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if ($null -eq $cmd) { continue }
        if ($cmd.Source -like "*WindowsApps*") { continue }
        try {
            if ($cand -eq "py") {
                $ver = & py -3 -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')" 2>$null
                if ($LASTEXITCODE -eq 0 -and $ver) { return @{ Exe = "py"; Prefix = @("-3") } }
            } else {
                $ver = & $cmd.Source -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')" 2>$null
                if ($LASTEXITCODE -eq 0 -and $ver) { return @{ Exe = $cmd.Source; Prefix = @() } }
            }
        } catch {}
    }
    throw "Python >= 3.10 not found. Install Python 3.11+ from https://www.python.org/downloads/ and re-run install.ps1."
}

$SysPy = Find-SystemPython

if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating virtual environment at $VenvDir ..."
    $uvCmd = Get-Command "uv" -ErrorAction SilentlyContinue
    if ($null -ne $uvCmd) {
        & $uvCmd.Source venv $VenvDir
    } else {
        $argsList = @($SysPy.Prefix) + @("-m", "venv", $VenvDir)
        & $SysPy.Exe @argsList
    }
}

$PyExe = if (Test-Path $VenvPython) { $VenvPython } else { $SysPy.Exe }

if (Test-Path $VenvPython) {
    Write-Host "Installing optional TUI dependencies (prompt-toolkit, pygments, wcwidth)..."
    $uvCmd = Get-Command "uv" -ErrorAction SilentlyContinue
    try {
        if ($null -ne $uvCmd) {
            & $uvCmd.Source pip install --python $VenvPython prompt-toolkit pygments wcwidth | Out-Null
        } else {
            & $VenvPython -m pip install --quiet prompt-toolkit pygments wcwidth
        }
    } catch {
        Write-Warning "Optional TUI packages skipped (offline or pip unavailable); core CLI/MCP still works."
    }
}

if (-not (Test-Path $BinPath)) {
    Write-Host "Building bin\agx ..."
    & $PyExe -B (Join-Path $RepoRoot "scripts\pack.py")
}

New-Item -ItemType Directory -Force -Path $LocalBin | Out-Null
New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null

$CmdShim = Join-Path $LocalBin "agx.cmd"
# Run the real interpreter, not the venv launcher stub: Chrome launched under the stub's job object
# exits immediately (breaks `agx login --cdp-login`). The venv is only used for its site-packages.
if (Test-Path $VenvPython) {
    $SitePkgs = Join-Path $VenvDir "Lib\site-packages"
    $RealPy = (& $SysPy.Exe @($SysPy.Prefix) -c "import sys; print(sys.executable)").Trim()
    $ShimBody = "@echo off`r`nset `"PYTHONPATH=$SitePkgs;%PYTHONPATH%`"`r`n`"$RealPy`" `"$BinPath`" %*`r`n"
} else {
    $ShimBody = "@echo off`r`n`"$PyExe`" `"$BinPath`" %*`r`n"
}
Set-Content -Path $CmdShim -Value $ShimBody -Encoding Ascii

if (-not $NoPathUpdate) {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = if ($userPath) { $userPath -split ";" | Where-Object { $_ -ne "" } } else { @() }
    if ($parts -notcontains $LocalBin) {
        $newPath = (($parts + $LocalBin) -join ";")
        [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        Write-Host "Added $LocalBin to User PATH (open a new terminal to use 'agx' everywhere)."
    }
}

Write-Host ""
Write-Host "Installed agx for Windows:"
Write-Host "  Shim   : $CmdShim"
Write-Host "  Binary : $BinPath"
Write-Host "  Config : $ConfigDir"
Write-Host ""
Write-Host "Next steps:"
Write-Host "  1. Login via browser cURL: agx login --clipboard --wait"
Write-Host "     (or interactive CDP): agx login --cdp-login"
Write-Host "  2. Install Antigravity/Claude relay: agx mcp-agent install"
Write-Host "  3. Run autonomous tool mode: agx snapgent `"Read README.md and summarize`""
