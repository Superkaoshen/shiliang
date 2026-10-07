@echo off
setlocal
cd /d "%~dp0"
if exist "D:\anaconda3\python.exe" (
  set "PYTHON_CMD=D:\anaconda3\python.exe"
) else (
  set "PYTHON_CMD=python"
)
echo Vectorizer 管理中心: http://127.0.0.1:7070
call "%PYTHON_CMD%" admin_server.py
pause
