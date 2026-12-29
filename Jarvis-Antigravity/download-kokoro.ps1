$ErrorActionPreference = 'Stop'
$projectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $projectDir

$kokoroDir = Join-Path $projectDir "models\kokoro"
New-Item -ItemType Directory -Force -Path $kokoroDir | Out-Null

$modelUrl = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx"
$voicesUrl = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"

$modelOut = Join-Path $kokoroDir "kokoro-v1.0.int8.onnx"
$voicesOut = Join-Path $kokoroDir "voices-v1.0.bin"

$venvPy = Join-Path $projectDir ".venv\Scripts\python.exe"
if (Test-Path $venvPy) {
    Write-Host "Installing kokoro-onnx into .venv..." -ForegroundColor Cyan
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($uvCmd) {
        & uv pip install --python $venvPy "kokoro-onnx>=0.4.0"
    } else {
        & $venvPy -m pip install "kokoro-onnx>=0.4.0"
    }
}

if (-not (Test-Path $modelOut)) {
    Write-Host "Downloading kokoro-v1.0.int8.onnx (~88 MB)..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $modelUrl -OutFile $modelOut -UseBasicParsing
} else {
    Write-Host "kokoro-v1.0.int8.onnx already present." -ForegroundColor Green
}

if (-not (Test-Path $voicesOut)) {
    Write-Host "Downloading voices-v1.0.bin (~28 MB)..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $voicesUrl -OutFile $voicesOut -UseBasicParsing
} else {
    Write-Host "voices-v1.0.bin already present." -ForegroundColor Green
}

Write-Host "Offline Kokoro British voice pack ready (bm_george / pm_santa)!" -ForegroundColor Green
