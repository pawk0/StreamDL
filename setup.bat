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
if errorlevel 1 goto pip_setup

rem ---- Preferred path: uv installs the exact versions pinned in uv.lock ----
rem uv downloads a suitable Python automatically if none is installed.
echo [*] uv found. Installing locked dependencies into .venv...
if "%DEV%"=="1" (
    uv sync --locked
) else (
    uv sync --locked --no-dev
)
if errorlevel 1 goto install_failed

rem Sites change often, so yt-dlp is always moved to its newest release
rem instead of staying on the version pinned in uv.lock.
echo [*] Updating yt-dlp to the latest release...
uv pip install --python ".venv\Scripts\python.exe" --upgrade yt-dlp
if errorlevel 1 goto install_failed
goto post_install

rem ---- Fallback path: python -m venv + pip with requirements exported from uv.lock ----
:pip_setup
echo [*] uv not found. Falling back to python -m venv + pip.
echo     For faster, locked installs, install uv: winget install --id=astral-sh.uv -e
echo.

if exist ".venv\Scripts\python.exe" goto pip_venv_ready
echo [*] Creating virtual environment (.venv)...
python -m venv .venv
if errorlevel 1 goto venv_failed
goto pip_install

:pip_venv_ready
echo [*] Virtual environment found.

:pip_install
set "REQS=requirements.txt"
if "%DEV%"=="1" set "REQS=requirements-dev.txt"
echo [*] Upgrading pip and installing %REQS%...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto install_failed
".venv\Scripts\python.exe" -m pip install -r "%REQS%"
if errorlevel 1 goto install_failed

echo [*] Updating yt-dlp to the latest release...
".venv\Scripts\python.exe" -m pip install --upgrade yt-dlp
if errorlevel 1 goto install_failed

rem ---- Shared steps ----
:post_install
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

:venv_failed
echo [!] Failed to create virtual environment. Ensure Python is installed and in PATH, or install uv.
pause
exit /b 1

:install_failed
echo [!] Failed to install requirements.
pause
exit /b 1

:playwright_failed
echo [!] Failed to install Playwright Chromium and Firefox.
pause
exit /b 1
