@echo off
REM Author: Jaco Smit & Google Gemini
REM Date: 2026-12-22
REM Description: Local launcher for Prowlarr_Companion web dashboard with
REM              reliable Python discovery, automatic dependency installation, and logging.

setlocal EnableExtensions EnableDelayedExpansion
title Prowlarr Companion — Log Console
cd /d "%~dp0"

set "LOG_DIR=%~dp0logs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"
set "LAUNCHER_LOG=%LOG_DIR%\launcher.log"

echo [%date% %time%] --- Starting Prowlarr_Companion launcher --- >> "%LAUNCHER_LOG%"

set "PYTHON_EXE="

REM 1. Prefer project virtual environment if present
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
)

REM 2. Check standard per-user Python Install Manager bin path
if not defined PYTHON_EXE (
    if exist "%LOCALAPPDATA%\Python\bin\python.exe" (
        set "PYTHON_EXE=%LOCALAPPDATA%\Python\bin\python.exe"
    )
)

REM 3. Search PATH for a real python.exe (skipping Microsoft Store WindowsApps stubs)
if not defined PYTHON_EXE (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        if not defined PYTHON_EXE (
            echo "%%P" | findstr /i "WindowsApps" >nul
            if errorlevel 1 (
                "%%P" --version >nul 2>&1
                if !errorlevel!==0 set "PYTHON_EXE=%%P"
            )
        )
    )
)

REM 4. Fallback to py launcher if working
if not defined PYTHON_EXE (
    where py >nul 2>&1
    if !errorlevel!==0 (
        py --version >nul 2>&1
        if !errorlevel!==0 set "PYTHON_EXE=py"
    )
)

if not defined PYTHON_EXE (
    echo [ERROR] No working Python 3.10+ interpreter found.
    echo [%date% %time%] [ERROR] No working Python interpreter found. >> "%LAUNCHER_LOG%"
    pause
    exit /b 1
)

echo Using Python: %PYTHON_EXE%
echo [%date% %time%] Using Python: %PYTHON_EXE% >> "%LAUNCHER_LOG%"

REM Automatically install any missing required modules
"%PYTHON_EXE%" -c "import fastapi, uvicorn, httpx" >nul 2>&1
if not %errorlevel%==0 (
    echo Installing required Python modules from requirements.txt ...
    echo [%date% %time%] Missing modules detected; running pip install -r requirements.txt >> "%LAUNCHER_LOG%"
    "%PYTHON_EXE%" -m pip install --disable-pip-version-check -r "%~dp0requirements.txt" >> "%LAUNCHER_LOG%" 2>&1
    if not !errorlevel!==0 (
        echo [ERROR] Failed to install required Python modules. See "%LAUNCHER_LOG%".
        echo [%date% %time%] [ERROR] pip install failed. >> "%LAUNCHER_LOG%"
        pause
        exit /b 1
    )
    echo [%date% %time%] Required Python modules installed successfully. >> "%LAUNCHER_LOG%"
)

echo Starting Prowlarr_Companion on http://127.0.0.1:8787 ...
echo If a session is already running, it will be closed gracefully and your open tab reused.
echo Press Ctrl+C in this window to stop the server.
echo.

"%PYTHON_EXE%" "%~dp0prowlarr_companion.py"
set "EXIT_CODE=%errorlevel%"

echo [%date% %time%] prowlarr_companion.py exited with code %EXIT_CODE% >> "%LAUNCHER_LOG%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Prowlarr_Companion stopped unexpectedly (exit code %EXIT_CODE%).
    echo Check logs in "%LOG_DIR%" for details.
    pause
)
endlocal
