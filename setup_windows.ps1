[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $root

$baseExe = $null
$basePrefix = @()
if (Get-Command py -ErrorAction SilentlyContinue) {
    $baseExe = (Get-Command py).Source
    $basePrefix = @("-3")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $baseExe = (Get-Command python).Source
} else {
    throw "Python 3.11+ was not found. Install it from https://www.python.org/downloads/windows/ first."
}

& $baseExe @basePrefix -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if ($LASTEXITCODE -ne 0) {
    throw "Python 3.11+ is required."
}

$venvDir = Join-Path $root ".venv"
$venvPython = Join-Path $venvDir "Scripts\python.exe"
if ((Test-Path -LiteralPath $venvDir) -and -not (Test-Path -LiteralPath $venvPython)) {
    $resolvedRoot = [System.IO.Path]::GetFullPath($root)
    $resolvedVenv = [System.IO.Path]::GetFullPath($venvDir)
    if (
        [System.IO.Path]::GetDirectoryName($resolvedVenv) -ne $resolvedRoot -or
        [System.IO.Path]::GetFileName($resolvedVenv) -ne ".venv"
    ) {
        throw "Refusing to replace an unexpected virtual environment path: $resolvedVenv"
    }
    Write-Host "Removing the non-Windows .venv copied from Linux..."
    Remove-Item -LiteralPath $resolvedVenv -Recurse -Force
}

if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host "Creating Windows virtual environment in .venv ..."
    & $baseExe @basePrefix -m venv $venvDir
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create .venv."
    }
}

Write-Host "[1/3] Installing Python packages (editable project + TUI + browser automation)..."
& $venvPython -m pip install --disable-pip-version-check -e ".[tui,browser]"
if ($LASTEXITCODE -ne 0) {
    throw "Python dependency installation failed."
}

Write-Host "[2/3] Ensuring Playwright Chromium is installed..."
& $venvPython -m playwright install chromium
if ($LASTEXITCODE -ne 0) {
    throw "Playwright Chromium installation failed."
}

Write-Host "[3/3] Verifying imports..."
& $venvPython -c "import rich, textual, playwright, cs2_tradeup; print('Windows environment is ready.')"
if ($LASTEXITCODE -ne 0) {
    throw "Environment verification failed."
}

Write-Host "Start the web UI with: .\run_web.cmd"
