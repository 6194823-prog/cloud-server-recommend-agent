@echo off
chcp 65001 >nul
setlocal

rem Cloud Advisor web UI launcher.
rem Usage: scripts\start_web.bat [port]   (default port 8077)
rem Keeps the window open so the log stays visible after the server exits.

cd /d "%~dp0.."

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8077"

set "PYTHONIOENCODING=utf-8"

echo ============================================
echo  Cloud Advisor - web chat UI
echo  http://127.0.0.1:%PORT%
echo  Press Ctrl+C to stop.
echo ============================================
echo.

python -m cloud_advisor.cli serve --port %PORT%

echo.
echo Server stopped.
pause
