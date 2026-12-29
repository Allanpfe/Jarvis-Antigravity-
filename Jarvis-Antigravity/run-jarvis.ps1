$ErrorActionPreference = 'Stop'
$projectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $projectDir
$py = Join-Path $projectDir ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Host "[ERROR] .venv not found. Run Install-Jarvis.bat first." -ForegroundColor Red
    exit 1
}
& $py "$projectDir\jarvis.py" @args
