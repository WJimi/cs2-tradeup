[CmdletBinding()]
param(
    [string]$DbPath = "forge.db",
    [ValidateRange(1, 65535)]
    [int]$Port = 8765,
    [string]$BindHost = "127.0.0.1",
    [switch]$Open
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $root

$venvPython = Join-Path $root ".venv\Scripts\python.exe"
$pythonExe = $null
$pythonPrefix = @()
if (Test-Path -LiteralPath $venvPython) {
    $pythonExe = $venvPython
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $pythonExe = (Get-Command py).Source
    $pythonPrefix = @("-3")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $pythonExe = (Get-Command python).Source
} else {
    throw "Python 3.11+ was not found. Install Python or run .\setup_windows.cmd first."
}

$env:PYTHONPATH = Join-Path $root "src"
$cliArgs = @(
    "-m", "cs2_tradeup", "web",
    "--db", $DbPath,
    "--host", $BindHost,
    "--port", [string]$Port
)
if ($Open) {
    $cliArgs += "--open-browser"
}

& $pythonExe @pythonPrefix @cliArgs
exit $LASTEXITCODE
