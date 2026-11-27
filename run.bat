@echo off
cd /d "%~dp0"
if errorlevel 1 (
    echo ERROR: Could not switch to the project directory.
    pause
    exit /b 1
)
setlocal

rem --- Detect a working Python 3 interpreter ---
set "GLOBAL_PYTHON="
py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>nul
if not errorlevel 1 set "GLOBAL_PYTHON=py -3"
if not defined GLOBAL_PYTHON (
    python -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>nul
    if not errorlevel 1 set "GLOBAL_PYTHON=python"
)
if not defined GLOBAL_PYTHON (
    python3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>nul
    if not errorlevel 1 set "GLOBAL_PYTHON=python3"
)
if not defined GLOBAL_PYTHON goto no_python

rem --- Create .venv if missing ---
if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment ...
    call %GLOBAL_PYTHON% -m venv .venv
)

rem --- Test whether .venv is usable (Smart App Control may block it) ---
set "USE_VENV="
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>nul
    if not errorlevel 1 set "USE_VENV=1"
)
if not defined USE_VENV (
    echo NOTE: .venv could not be created or is blocked by Windows Smart App Control.
    echo       Falling back to the detected global Python: %GLOBAL_PYTHON%
)

rem --- Install core dependencies ---
if defined USE_VENV (
    ".venv\Scripts\python.exe" -m pip install --prefer-binary -r requirements.txt
) else (
    call %GLOBAL_PYTHON% -m pip install --prefer-binary -r requirements.txt
)
if errorlevel 1 goto core_install_failed

rem --- Attempt optional scrapers (non-fatal) ---
if defined USE_VENV (
    ".venv\Scripts\python.exe" -m pip install --prefer-binary -r requirements-optional.txt
) else (
    call %GLOBAL_PYTHON% -m pip install --prefer-binary -r requirements-optional.txt
)
if errorlevel 1 echo NOTE: Optional scrapers were not installed; the core app will still run.

rem --- Open browser and start the server ---
start "" "http://127.0.0.1:8000"
echo.
echo Starting server at http://127.0.0.1:8000  (press Ctrl+C to stop)
echo.
if defined USE_VENV (
    ".venv\Scripts\python.exe" app.py
) else (
    call %GLOBAL_PYTHON% app.py
)
pause
exit /b %errorlevel%

:no_python
echo.
echo ERROR: Python 3.10 or newer was not found on this system.
echo        Install Python from https://www.python.org/downloads/
echo        and make sure to check "Add Python to PATH" during installation.
echo.
pause
exit /b 1

:core_install_failed
echo.
echo ERROR: Core dependency installation failed.
echo        Check your internet connection and Python installation.
echo.
pause
exit /b 1
