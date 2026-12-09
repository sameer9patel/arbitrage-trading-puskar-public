@echo off
setlocal
cd /d "%~dp0"
title Pushkar Arbitrage Trading Suite [Local Server Port 8888]

echo ============================================================
echo   PUSHKAR ARBITRAGE TRADING SUITE (LOCAL SERVER)
echo   Delta Exchange India ^<---^> CoinDCX Futures Engine
echo ============================================================
echo.

set PORT=8888
set LAN_IP=192.168.31.95

echo [*] Checking if Local Server is already active on port %PORT%...

powershell -NoProfile -Command "try { $r = (New-Object System.Net.Sockets.TcpClient).Connect('127.0.0.1', %PORT%); exit 0 } catch { exit 1 }" 2>nul

if %errorlevel% equ 0 (
    echo.
    echo ============================================================
    echo  [OK] Local Server is ALREADY RUNNING on Port %PORT%!
    echo ------------------------------------------------------------
    echo  Local PC URL     : http://localhost:%PORT%
    echo  Local Network IP : http://%LAN_IP%:%PORT%
    echo ============================================================
    echo.
    echo Opening Trading Dashboard in your browser...
    start "" "http://localhost:%PORT%"
    ping 127.0.0.1 -n 3 >nul
    exit /b 0
)

echo [*] Server is not running yet. Preparing to launch...
echo.

set PYTHON_EXE=.\.venv\Scripts\python.exe

if not exist "%PYTHON_EXE%" (
    echo [!] Virtual environment python not found at %PYTHON_EXE%!
    echo [*] Checking system python...
    where python >nul 2>nul
    if %errorlevel% neq 0 (
        echo [ERROR] Python is not installed or not in PATH!
        echo Please install Python 3.12 or create the .venv folder.
        pause
        exit /b 1
    )
    set PYTHON_EXE=python
)

echo [OK] Python detected: %PYTHON_EXE%
echo.
echo [*] Opening Trading Dashboard in your browser in 2 seconds...
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 2; Start-Process 'http://localhost:%PORT%'"

echo.
echo ============================================================
echo   STARTING PUSHKAR ARBITRAGE SERVER ON PORT %PORT%
echo ------------------------------------------------------------
echo  Local PC URL     : http://localhost:%PORT%
echo  Local Network IP : http://%LAN_IP%:%PORT%
echo ------------------------------------------------------------
echo  (Press Ctrl+C in this window or close it to stop the server)
echo ============================================================
echo.

"%PYTHON_EXE%" server.py

if %errorlevel% neq 0 (
    echo.
    echo [!] Server terminated with an exit code: %errorlevel%
    pause
)
