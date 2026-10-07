@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

netstat -ano | findstr /R /C:":7090 .*LISTENING" >nul
if not errorlevel 1 (
    echo [ERROR] A Vectorizer service is already listening on port 7090.
    echo Stop the existing service before starting this launcher.
    pause
    exit /b 1
)

for /f "usebackq delims=" %%A in (`powershell -NoProfile -Command "[Environment]::GetEnvironmentVariable('STORAGE_ACCESS_KEY', 'User')"`) do set "STORAGE_ACCESS_KEY=%%A"
for /f "usebackq delims=" %%A in (`powershell -NoProfile -Command "[Environment]::GetEnvironmentVariable('STORAGE_SECRET_KEY', 'User')"`) do set "STORAGE_SECRET_KEY=%%A"
if "%STORAGE_ACCESS_KEY%"=="" (
    echo [ERROR] STORAGE_ACCESS_KEY is not configured in the Windows user environment.
    pause
    exit /b 1
)
if "%STORAGE_SECRET_KEY%"=="" (
    echo [ERROR] STORAGE_SECRET_KEY is not configured in the Windows user environment.
    pause
    exit /b 1
)

echo.
echo  ==========================================================================
echo  Vectorizer Service Launcher
echo  ==========================================================================
echo.

echo [1/3] Checking Python environment...
set "PYTHON_CMD="
set "PYTHON_MODE="

if exist "D:\anaconda3\python.exe" (
    set "PYTHON_CMD=D:\anaconda3\python.exe"
    set "PYTHON_MODE=direct"
) else if exist ".venv\Scripts\python.exe" (
    set "PYTHON_CMD=.venv\Scripts\python.exe"
    set "PYTHON_MODE=direct"
) else (
    where python >nul 2>nul
    if not errorlevel 1 (
        set "PYTHON_CMD=python"
        set "PYTHON_MODE=direct"
    )
)

if not defined PYTHON_CMD (
    echo [ERROR] Python was not found.
    echo Run install_dependencies^(1^).bat first, or install Python / make sure PATH is set.
    pause
    exit /b 1
)

call "%PYTHON_CMD%" --version

if errorlevel 1 (
    echo [ERROR] Python environment check failed.
    pause
    exit /b 1
)

echo [OK] Python is available.
echo.
echo [2/3] Ensuring 6 Chrome debug windows...

set "CHROME_PATH="
if exist "C:\Program Files\Google\Chrome\Application\chrome.exe" (
    set "CHROME_PATH=C:\Program Files\Google\Chrome\Application\chrome.exe"
) else if exist "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe" (
    set "CHROME_PATH=C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
) else if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" (
    set "CHROME_PATH=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
) else (
    echo [ERROR] Chrome was not found.
    pause
    exit /b 1
)

call :ensure_chrome 9222
call :ensure_chrome 9223
call :ensure_chrome 9224
call :ensure_chrome 9225
call :ensure_chrome 9226
call :ensure_chrome 9227

echo.
echo Chrome 9222-9224 use aiwtsl; Chrome 9225-9227 use Outlook. The service signs in automatically.
echo Then press any key to start the service loop.
pause >nul

echo.
echo [3/3] Starting Vectorizer service loop...

:service_loop
call :ensure_chrome 9222
call :ensure_chrome 9223
call :ensure_chrome 9224
call :ensure_chrome 9225
call :ensure_chrome 9226
call :ensure_chrome 9227

call "%PYTHON_CMD%" vectorizer_server.py

set "EXIT_CODE=%ERRORLEVEL%"
if "%EXIT_CODE%"=="0" (
    echo.
    echo Service stopped normally.
    pause
    exit /b 0
)

echo.
echo [WARN] Service exited with code %EXIT_CODE%. Restarting in 5 seconds...
timeout /t 5 /nobreak >nul
goto service_loop

:ensure_chrome
set "PORT=%~1"
netstat -an | find ":%PORT%" | find "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [OK] Chrome debug port %PORT% is already active.
    exit /b 0
)

echo Starting Chrome on port %PORT%...
start "" "%CHROME_PATH%" --remote-debugging-port=%PORT% --user-data-dir=chrome-data-vectorizer-%PORT% --disable-web-security --disable-features=VizDisplayCompositor --new-window https://vectorizer.ai/
timeout /t 2 /nobreak >nul
exit /b 0
