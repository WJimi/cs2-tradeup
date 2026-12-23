[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ForwardArgs = @()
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
& $pythonExe @pythonPrefix (Join-Path $root "src\shell.py") @ForwardArgs
exit $LASTEXITCODE
