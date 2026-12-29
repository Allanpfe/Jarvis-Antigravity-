$ErrorActionPreference = 'Stop'
$projectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $projectDir

Write-Host "===============================================" -ForegroundColor Cyan
Write-Host "  J.A.R.V.I.S. Standalone Setup" -ForegroundColor Cyan
Write-Host "===============================================" -ForegroundColor Cyan
Write-Host ""

# 1. Check Python 3.11 / uv
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
$pyCmd = $null
$pyArgs = @()

if (Get-Command py -ErrorAction SilentlyContinue) {
    try {
        $ver = & py -3.11 --version 2>$null
        if ($LASTEXITCODE -eq 0) {
            $pyCmd = "py"
            $pyArgs = @("-3.11")
        }
    } catch {}
}
if (-not $pyCmd -and (Get-Command python -ErrorAction SilentlyContinue)) {
    $verOut = & python --version 2>&1
    if ($verOut -match "3\.11") {
        $pyCmd = "python"
    }
}

if (-not $uvCmd -and -not $pyCmd) {
    Write-Host "[ERROR] Python 3.11 (or uv) was not found." -ForegroundColor Red
    Write-Host "Please install Python 3.11 from https://www.python.org/downloads/ (check 'Add Python to PATH') or install uv, then re-run Install-Jarvis.bat." -ForegroundColor Yellow
    exit 1
}

# 2. Create .venv if missing
$venvPy = Join-Path $projectDir ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "[1/5] Creating virtual environment (.venv)..." -ForegroundColor Cyan
    if ($uvCmd) {
        & uv venv --python 3.11 "$projectDir\.venv"
    } else {
        & $pyCmd @pyArgs -m venv "$projectDir\.venv"
    }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) {
        Write-Host "[ERROR] Failed to create Python 3.11 .venv." -ForegroundColor Red
        exit 1
    }
} else {
    Write-Host "[1/5] Virtual environment (.venv) already exists." -ForegroundColor Green
}

# 3. Install dependencies from requirements.txt
Write-Host "[2/5] Installing Python dependencies..." -ForegroundColor Cyan
$reqFile = Join-Path $projectDir "requirements.txt"
if ($uvCmd) {
    & uv pip install --python $venvPy -r $reqFile
} else {
    & $venvPy -m pip install --upgrade pip
    & $venvPy -m pip install -r $reqFile
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] Dependency installation failed." -ForegroundColor Red
    exit 1
}

# 4. Compile JarvisClapSentinel.exe if missing
$sentinelExe = Join-Path $projectDir "JarvisClapSentinel.exe"
$sentinelCs = Join-Path $projectDir "JarvisClapSentinel.cs"
if (-not (Test-Path $sentinelExe) -and (Test-Path $sentinelCs)) {
    $csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    if (Test-Path $csc) {
        Write-Host "[3/5] Compiling JarvisClapSentinel.exe..." -ForegroundColor Cyan
        & $csc /nologo /target:winexe /optimize+ /out:$sentinelExe $sentinelCs
    } else {
        Write-Host "[WARN] .NET csc.exe not found; skipping Clap Sentinel build." -ForegroundColor Yellow
    }
} else {
    Write-Host "[3/5] JarvisClapSentinel.exe is ready." -ForegroundColor Green
}

# 5. Verify Google Antigravity CLI (`agy`) & account sign-in
Write-Host "[4/5] Checking Google Antigravity CLI (agy)..." -ForegroundColor Cyan
$agyExe = $null
$whichAgy = Get-Command agy -ErrorAction SilentlyContinue
if ($whichAgy) {
    $agyExe = $whichAgy.Source
} else {
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Antigravity\bin\agy.cmd"),
        (Join-Path $env:LOCALAPPDATA "Programs\Antigravity\bin\agy.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Antigravity\agy.exe"),
        (Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"),
        (Join-Path $env:LOCALAPPDATA "agy\bin\agy.cmd"),
        (Join-Path $env:ProgramFiles "Antigravity\bin\agy.cmd"),
        (Join-Path $env:ProgramFiles "Antigravity\agy.exe")
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { $agyExe = $c; break }
    }
}

if (-not $agyExe) {
    Write-Host "[WARN] Google Antigravity ('agy') was NOT found on this PC." -ForegroundColor Yellow
    Write-Host "       Install Google Antigravity from https://antigravity.google and sign into your own account before launching Jarvis." -ForegroundColor Yellow
} else {
    Write-Host "       Found Antigravity CLI: $agyExe" -ForegroundColor Green
    $prevAcct = $env:AGY_ACCOUNT
    Remove-Item Env:AGY_ACCOUNT -ErrorAction SilentlyContinue
    try {
        $checkOut = & $agyExe models 2>&1 | Out-String
        if ($LASTEXITCODE -ne 0 -or $checkOut -match "(?i)(not logged in|not authenticated|login required|sign in|unauthorized|no credentials)") {
            Write-Host "[WARN] You do not appear to be signed into Antigravity yet." -ForegroundColor Yellow
            Write-Host "       Run 'agy login' or sign into your own account inside the Google Antigravity app." -ForegroundColor Yellow
        } else {
            Write-Host "       Antigravity account check passed (using your local signed-in account)." -ForegroundColor Green
        }
    } catch {
        Write-Host "[WARN] Could not verify Antigravity login automatically. Make sure you are signed into Antigravity." -ForegroundColor Yellow
    } finally {
        if ($prevAcct) { $env:AGY_ACCOUNT = $prevAcct }
    }
}

# 6. Optional Offline Kokoro British Voice Pack & Desktop Shortcuts
Write-Host ""
Write-Host "[5/5] Optional extras:" -ForegroundColor Cyan
Write-Host "  By default, Jarvis uses Microsoft Edge Neural British voices (en-GB-RyanNeural) with zero extra downloads." -ForegroundColor Gray
$ansKokoro = Read-Host "Download optional offline Kokoro British voice pack (~140 MB)? [y/N]"
if ($ansKokoro -match "^[Yy]") {
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $projectDir "download-kokoro.ps1")
}

$ansShortcuts = Read-Host "Create Desktop shortcuts for 'J.A.R.V.I.S.' and 'J.A.R.V.I.S. Clap Sentinel'? [Y/n]"
if ([string]::IsNullOrWhiteSpace($ansShortcuts) -or $ansShortcuts -match "^[Yy]") {
    try {
        $desktop = [Environment]::GetFolderPath("Desktop")
        $ws = New-Object -ComObject WScript.Shell

        $sc1 = $ws.CreateShortcut((Join-Path $desktop "J.A.R.V.I.S..lnk"))
        $sc1.TargetPath = Join-Path $projectDir "Start-Jarvis.bat"
        $sc1.WorkingDirectory = $projectDir
        $sc1.Description = "Launch J.A.R.V.I.S. Voice & Desktop Assistant"
        $sc1.Save()

        if (Test-Path $sentinelExe) {
            $sc2 = $ws.CreateShortcut((Join-Path $desktop "J.A.R.V.I.S. Clap Sentinel.lnk"))
            $sc2.TargetPath = $sentinelExe
            $sc2.WorkingDirectory = $projectDir
            $sc2.Description = "Double-clap to launch or wake J.A.R.V.I.S."
            $sc2.Save()
        }
        Write-Host "       Desktop shortcuts created." -ForegroundColor Green
    } catch {
        Write-Host "[WARN] Could not create Desktop shortcuts: $_" -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "Setup complete! Launch Jarvis anytime with Start-Jarvis.bat or Start-Jarvis-With-Clap.bat." -ForegroundColor Green
