@echo off
title Pushkar Arbitrage Suite - Delta Exchange & CoinDCX
color 0A
cd /d "%~dp0"

echo ======================================================================
echo          PUSHKAR ARBITRAGE TRADING SUITE (LOCAL SETUP)
echo       Delta Exchange India ⟷ CoinDCX Funding Rate Hedger
echo ======================================================================
echo.

:: 1. Check Python
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python is not found on your system PATH!
    echo Please install Python 3.10+ from python.org and check "Add Python to PATH".
    pause
    exit /b 1
)

:: 2. Check / Create Virtual Environment
if not exist ".venv\Scripts\activate.bat" (
    echo [*] Creating local Python virtual environment (.venv)...
    python -m venv .venv
    if %errorlevel% neq 0 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

:: 3. Activate Virtual Environment
echo [*] Activating virtual environment...
call .venv\Scripts\activate.bat

:: 4. Install Dependencies
echo [*] Checking and installing dependencies...
pip install -r requirements.txt --quiet
if %errorlevel% neq 0 (
    echo [!] Pip install had warnings/issues, retrying without quiet...
    pip install -r requirements.txt
)

:: 5. Launch Browser & Start Server
echo.
echo ======================================================================
echo   [SUCCESS] Starting Server on http://localhost:8888
echo   Opening dashboard in your web browser...
echo   Press CTRL+C anytime in this window to stop the server.
echo ======================================================================
echo.

start "" "http://localhost:8888"

python server.py

pause
