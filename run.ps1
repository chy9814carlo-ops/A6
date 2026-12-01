param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

$python = Join-Path $here ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "Virtual environment not found: $python"
}

Write-Host "A6 portal: http://${BindHost}:${Port}/"
& $python -m uvicorn ui.app:app --app-dir src --host $BindHost --port $Port
