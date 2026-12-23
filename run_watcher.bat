@echo off
rem Starts the Codex token watcher and opens it in your browser.
cd /d "%~dp0"
py -3 --version >nul 2>nul
if not errorlevel 1 (
  py -3 codex_watch.py %*
  goto end
)
python --version >nul 2>nul
if not errorlevel 1 (
  python codex_watch.py %*
  goto end
)
echo Python 3.9 or newer is needed. Get it free from https://www.python.org/downloads/
echo then run this file again.
:end
pause
