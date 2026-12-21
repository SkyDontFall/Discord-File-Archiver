# Checks prerequisites and configures the Disbott Python virtual environment on Windows.
$ErrorActionPreference = "Stop"

Write-Host "=== Disbott Windows Environment Setup ===" -ForegroundColor Cyan

# 1. Check 7-Zip
$szPaths = @(
    "C:\Program Files\7-Zip\7z.exe",
    "C:\Program Files (x86)\7-Zip\7z.exe"
)
$szFound = $szPaths | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $szFound) {
    $cmd = Get-Command 7z -ErrorAction SilentlyContinue
    if ($cmd) { $szFound = $cmd.Source }
}
if ($szFound) {
    Write-Host "[OK] 7-Zip found: $szFound" -ForegroundColor Green
} else {
    Write-Host "[MISSING] 7-Zip not found. Install via: winget install 7zip.7zip" -ForegroundColor Yellow
}

# 2. Check Bitwarden CLI
$bwFound = Get-Command bw -ErrorAction SilentlyContinue
if (-not $bwFound) {
    # Same folder the app checks: "tools" in the per-user data folder, not in this checkout.
    $dataDir = if ($env:DISBOTT_HOME) { $env:DISBOTT_HOME } else { Join-Path $env:LOCALAPPDATA "Disbott" }
    $localBw = Join-Path $dataDir "tools\bw.exe"
    if (Test-Path $localBw) { $bwFound = $localBw }
}
if ($bwFound) {
    Write-Host "[OK] Bitwarden CLI found: $bwFound" -ForegroundColor Green
} else {
    Write-Host "[MISSING] Bitwarden CLI (bw.exe) not found." -ForegroundColor Yellow
    $ans = Read-Host "Install Bitwarden CLI now via winget? (y/N)"
    if ($ans -match "^[yY]") {
        winget install Bitwarden.CLI
    } else {
        Write-Host "You can install it later with: winget install Bitwarden.CLI" -ForegroundColor Gray
    }
}

# 3. Python venv
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "Creating Python virtual environment (.venv)..." -ForegroundColor Cyan
    python -m venv (Join-Path $PSScriptRoot ".venv")
}
Write-Host "Installing Python dependencies..." -ForegroundColor Cyan
& $venvPy -m pip install --upgrade pip
# requirements.lock pins exact versions (Playwright decides the Chromium build, which the
# Local Network Access fix depends on) and the hash of every file; requirements.txt only gives
# the allowed ranges. --require-hashes makes pip refuse any package whose hash does not match.
& $venvPy -m pip install --require-hashes -r (Join-Path $PSScriptRoot "requirements.lock")

Write-Host "Ensuring Playwright Chromium browser is installed..." -ForegroundColor Cyan
& (Join-Path $PSScriptRoot ".venv\Scripts\playwright.exe") install chromium

Write-Host "`nSetup complete! Launch GUI with: .\.venv\Scripts\python.exe run_gui.py" -ForegroundColor Green
