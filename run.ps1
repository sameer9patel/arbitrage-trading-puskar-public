# Pushkar Arbitrage Suite PowerShell Launcher
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

Write-Host "======================================================================" -ForegroundColor Green
Write-Host "         PUSHKAR ARBITRAGE TRADING SUITE (LOCAL SETUP)" -ForegroundColor Green
Write-Host "      Delta Exchange India ⟷ CoinDCX Funding Rate Hedger" -ForegroundColor Green
Write-Host "======================================================================" -ForegroundColor Green
Write-Host ""

# 1. Check Python
try {
    $pyVersion = & python --version
    Write-Host "[*] Found $pyVersion" -ForegroundColor Cyan
} catch {
    Write-Host "[ERROR] Python is not installed or not in PATH." -ForegroundColor Red
    pause
    exit 1
}

# 2. Virtual Environment
if (-not (Test-Path ".venv\Scripts\Activate.ps1")) {
    Write-Host "[*] Creating local virtual environment (.venv)..." -ForegroundColor Yellow
    python -m venv .venv
}

Write-Host "[*] Activating virtual environment..." -ForegroundColor Cyan
& .\.venv\Scripts\Activate.ps1

Write-Host "[*] Installing requirements..." -ForegroundColor Cyan
pip install -r requirements.txt --quiet

Write-Host ""
Write-Host "======================================================================" -ForegroundColor Green
Write-Host "  [SUCCESS] Starting Server on http://localhost:8888" -ForegroundColor Green
Write-Host "  Opening dashboard in your web browser..." -ForegroundColor Green
Write-Host "  Press CTRL+C anytime to stop." -ForegroundColor Green
Write-Host "======================================================================" -ForegroundColor Green
Write-Host ""

Start-Process "http://localhost:8888"
python server.py
