@echo off
setlocal
title Video Stream Downloader - Setup
cd /d "%~dp0"

echo ========================================================
echo   Video Stream Downloader - Environment Setup
echo ========================================================
echo.

set "DEV=0"
if /i "%~1"=="--dev" set "DEV=1"

where uv >nul 2>&1
if errorlevel 1 goto uv_missing

rem uv installs the exact versions pinned in uv.lock.
rem uv downloads a suitable Python automatically if none is installed.
echo [*] Installing locked dependencies into .venv...
if "%DEV%"=="1" (
    uv sync --locked
) else (
    uv sync --locked --no-dev
)
if errorlevel 1 goto install_failed

rem Sites change often, so yt-dlp is always moved to its newest release
rem instead of staying on the version pinned in uv.lock. Reading pyproject.toml
rem keeps its extras, whose YouTube scripts must match the yt-dlp version.
echo [*] Updating yt-dlp to the latest release...
uv pip install --python ".venv\Scripts\python.exe" --upgrade-package yt-dlp -r pyproject.toml
if errorlevel 1 goto install_failed

if not "%DEV%"=="1" goto done
echo [*] Installing Playwright Chromium and Firefox for the test suite...
".venv\Scripts\python.exe" -m playwright install chromium firefox
if errorlevel 1 goto playwright_failed

:done
echo.
echo ========================================================
echo   Setup completed successfully!
echo   Run 'run_server.bat' to start the local server.
echo ========================================================
echo.
pause
exit /b 0

:uv_missing
echo [!] uv not found. Install it, open a new terminal, then run setup.bat again:
echo     winget install --id=astral-sh.uv -e
pause
exit /b 1

:install_failed
echo [!] Failed to install dependencies.
pause
exit /b 1

:playwright_failed
echo [!] Failed to install Playwright Chromium and Firefox.
pause
exit /b 1
