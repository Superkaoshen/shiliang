@echo off
setlocal

chcp 65001 >nul
title Install Vectorizer Dependencies

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

set "VENV_DIR=.venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"
set "REQUIREMENTS=requirements.txt"

if not exist "%REQUIREMENTS%" (
    echo [ERROR] Cannot find "%REQUIREMENTS%" in "%SCRIPT_DIR%".
    pause
    exit /b 1
)

if not exist "%VENV_PYTHON%" (
    echo Creating local virtual environment: %VENV_DIR%

    set "BASE_PYTHON="
    where py >nul 2>nul
    if not errorlevel 1 set "BASE_PYTHON=py"

    if not defined BASE_PYTHON (
        where python >nul 2>nul
        if not errorlevel 1 set "BASE_PYTHON=python"
    )

    if not defined BASE_PYTHON (
        echo [ERROR] Python was not found. Install Python first.
        pause
        exit /b 1
    )

    if "%BASE_PYTHON%"=="py" (
        py -3 -m venv "%VENV_DIR%"
    ) else (
        "%BASE_PYTHON%" -m venv "%VENV_DIR%"
    )

    if errorlevel 1 (
        echo [ERROR] Failed to create local virtual environment.
        pause
        exit /b 1
    )
)

echo Installing dependencies from "%REQUIREMENTS%"...
"%VENV_PYTHON%" -m pip install -r "%REQUIREMENTS%"
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies.
    pause
    exit /b 1
)

echo Verifying dependencies...
"%VENV_PYTHON%" -c "import flask, flask_cors, DrissionPage"
if errorlevel 1 (
    echo [ERROR] Dependency verification failed.
    pause
    exit /b 1
)

echo Dependencies are ready.
echo Run start_service.bat to start the server.
pause
exit /b 0
