# Runs every lint, format, type, test and build check for the engine and the web app, a static
# safety check of docker-compose.yml, then makes sure no .env file is tracked by git.
# Stops at the first failure.
#
# Usage (from the repo root):
#   powershell -ExecutionPolicy Bypass -File scripts\check.ps1
#
# Written for Windows PowerShell 5.1 (also runs on PowerShell 7). Keep this file ASCII-only:
# PowerShell 5.1 reads BOM-less files as the local ANSI code page, which garbles other characters.

$ErrorActionPreference = "Stop"
Set-StrictMode -Version 2.0

# Resolve the repo root from this script's location, so the caller's directory does not matter.
$Root = Split-Path -Parent $PSScriptRoot
$EngineDir = Join-Path $Root "engine"
$WebDir = Join-Path $Root "web"

function Stop-Check([string]$Message) {
    Write-Host ""
    Write-Host ("CHECK FAILED: " + $Message) -ForegroundColor Red
    exit 1
}

# Runs one native program inside $Dir, shows its output and returns ONLY its exit code.
# PowerShell 5.1 does NOT stop when a native program fails, so every caller checks the exit code.
# "Stop" is relaxed while the program runs: otherwise harmless stderr output (npm warnings,
# for example) can be turned into a terminating error before we ever see the exit code.
function Invoke-Native([string]$Dir, [string]$Exe, [string[]]$Arguments) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    # -1 = "the program never ran"; a real run always overwrites it.
    $global:LASTEXITCODE = -1
    Push-Location -LiteralPath $Dir
    try {
        # Out-Host prints the output instead of returning it, so the function's result stays the exit code.
        & $Exe @Arguments | Out-Host
        $code = $global:LASTEXITCODE
    } finally {
        Pop-Location
        $ErrorActionPreference = $previous
    }
    return $code
}

# Prints the step, runs it and stops with a clear message if it failed.
function Invoke-Step([string]$Area, [string]$Dir, [string]$Exe, [string[]]$Arguments) {
    $display = (@($Exe) + $Arguments) -join " "
    Write-Host ""
    Write-Host ("==> [" + $Area + "] " + $display) -ForegroundColor Cyan
    $code = Invoke-Native $Dir $Exe $Arguments
    if ($code -ne 0) {
        Stop-Check ("[" + $Area + "] '" + $display + "' failed with exit code " + $code + " (see the output above).")
    }
}

# --- Engine -----------------------------------------------------------------
# Windows venvs put python in Scripts\, Linux/macOS venvs in bin/.
$WinPy = Join-Path $EngineDir ".venv\Scripts\python.exe"
$NixPy = Join-Path $EngineDir ".venv/bin/python"
if (Test-Path -LiteralPath $WinPy -PathType Leaf) {
    $Py = $WinPy
} elseif (Test-Path -LiteralPath $NixPy -PathType Leaf) {
    $Py = $NixPy
} else {
    Write-Host ""
    Write-Host "CHECK FAILED: the engine virtualenv was not found (engine\.venv)." -ForegroundColor Red
    Write-Host "Create it first (see README.md, 'Local dev'):"
    Write-Host "  cd engine"
    Write-Host "  py -3.11 -m venv .venv      (or py -3.12; if 'py' is not found: python -m venv .venv)"
    Write-Host '  .\.venv\Scripts\python -m pip install -c constraints.txt -e ".[dev]"'
    exit 1
}

Invoke-Step "engine" $EngineDir $Py @("-m", "ruff", "check", ".")
Invoke-Step "engine" $EngineDir $Py @("-m", "ruff", "format", "--check", ".")
Invoke-Step "engine" $EngineDir $Py @("-m", "pytest", "-q")

# --- Compose ----------------------------------------------------------------
# Docker is not installed on the dev machine, so check docker-compose.yml's safety rules
# statically (UI published on 127.0.0.1 only, tunnel-only ALLOWED_ORIGINS), and that the
# docs' setup, SSH tunnel and port-check commands are safe (scripts\test_setup_docs.py).
# The helpers live in scripts\ and reuse the engine
# venv, which already has PyYAML and pytest. 'pytest scripts' runs every scripts\test_*.py.
Invoke-Step "compose" $Root $Py @("-m", "ruff", "check", "scripts")
Invoke-Step "compose" $Root $Py @("-m", "ruff", "format", "--check", "scripts")
Invoke-Step "compose" $Root $Py @("-m", "pytest", "-q", "-p", "no:cacheprovider", "scripts")
Invoke-Step "compose" $Root $Py @("-I", "scripts/check_compose.py")

# --- Web --------------------------------------------------------------------
# Prefer npm.cmd on Windows: it works even where running npm.ps1 is blocked by execution policy.
$Npm = $null
foreach ($candidate in @("npm.cmd", "npm")) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) { $Npm = $candidate; break }
}
if ($null -eq $Npm) { Stop-Check "[web] npm was not found on PATH. Install Node.js 22.22.2 or newer." }

# Only install when node_modules is missing; 'npm ci' wipes and reinstalls everything, which is slow.
if (-not (Test-Path -LiteralPath (Join-Path $WebDir "node_modules") -PathType Container)) {
    Invoke-Step "web" $WebDir $Npm @("ci")
}
Invoke-Step "web" $WebDir $Npm @("run", "lint")
Invoke-Step "web" $WebDir $Npm @("run", "format:check")
Invoke-Step "web" $WebDir $Npm @("run", "typecheck")
Invoke-Step "web" $WebDir $Npm @("test")
Invoke-Step "web" $WebDir $Npm @("run", "build")

# --- Repo hygiene -----------------------------------------------------------
Write-Host ""
Write-Host "==> [repo] git must not track a .env file" -ForegroundColor Cyan
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Stop-Check "[repo] git was not found on PATH." }

$previous = $ErrorActionPreference
$ErrorActionPreference = "Continue"
Push-Location -LiteralPath $Root
try {
    & git rev-parse --is-inside-work-tree 2>$null | Out-Null
    $isRepo = ($LASTEXITCODE -eq 0)
    # '--error-unmatch' exits 0 only if git tracks (or has staged) the file, which must never happen.
    & git ls-files --error-unmatch .env 2>$null | Out-Null
    $envTracked = ($LASTEXITCODE -eq 0)
    # Belt and braces: no .env or .env.* file anywhere in the repo, except the .env.example template.
    $listed = @(& git ls-files -- ':(glob)**/.env' ':(glob)**/.env.*')
    $listCode = $LASTEXITCODE
} finally {
    Pop-Location
    $ErrorActionPreference = $previous
}
if (-not $isRepo) { Stop-Check ("[repo] " + $Root + " is not a git repository, so the .env check cannot run.") }
if ($envTracked) {
    Stop-Check "[repo] .env is tracked by git. Untrack it (git rm --cached .env), rotate every secret in it, and commit."
}
if ($listCode -ne 0) { Stop-Check "[repo] 'git ls-files' failed, so the .env check could not run." }
$trackedEnv = @($listed | Where-Object { $_ -and ($_ -notmatch '(^|/)\.env\.example$') })
if ($trackedEnv.Count -gt 0) {
    Stop-Check ("[repo] these env files are tracked by git and may contain secrets: " + ($trackedEnv -join ", "))
}
Write-Host "OK: no .env file is tracked."

Write-Host ""
Write-Host "All checks passed." -ForegroundColor Green
exit 0
