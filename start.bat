@echo off
rem phoros launcher: double-click to start the logger and the dashboard.
rem Uses ..\.venv if it exists, otherwise creates .venv here. Makes config.toml on first run.
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"

rem Which Python to use, in order:
rem   1. PHOROS_PYTHON, if set (full path to python.exe)
rem   2. a .venv in the folder above this one (a shared venv for several projects)
rem   3. .venv in this folder, created on first run
set "PY="
if defined PHOROS_PYTHON set "PY=%PHOROS_PYTHON%"
if not defined PY if exist "%~dp0..\.venv\Scripts\python.exe" set "PY=%~dp0..\.venv\Scripts\python.exe"
if not defined PY (
    if not exist ".venv\Scripts\python.exe" (
        echo First run: creating Python environment...
        python -m venv .venv || goto :nopython
    )
    set "PY=%~dp0.venv\Scripts\python.exe"
)
echo Using Python: %PY%

rem Install the dependencies only if one is missing (phoros itself runs from src).
"%PY%" -c "import numpy, h5py, pyvisa, dash, plotly" >nul 2>&1
if errorlevel 1 (
    echo Installing missing dependencies, this takes a minute...
    "%PY%" -m pip install -e . || goto :failed
)
"%PY%" -c "import phoros" || goto :failed

if not exist "config.toml" (
    copy /y config.example.toml config.toml >nul
    echo Created config.toml from config.example.toml ^(simulated DAQ^).
    echo Edit it to use the real DAQ970A.
)

echo Starting logger...
start "phoros logger" cmd /k ""%PY%" -m phoros.logger -c config.toml"
timeout /t 3 /nobreak >nul

echo Starting dashboard...
start "phoros dashboard" cmd /k ""%PY%" -m phoros.dashboard.app -c config.toml"
timeout /t 5 /nobreak >nul

start "" http://127.0.0.1:8050
echo.
echo Running. Close the "phoros logger" window to stop logging.
echo Closing the browser or the dashboard window does not stop logging.
timeout /t 10 >nul
exit /b 0

:nopython
echo.
echo Python was not found. Install Python 3.10+ from python.org and tick "Add Python to PATH".
pause
exit /b 1

:failed
echo.
echo Installing phoros failed. See the messages above.
pause
exit /b 1
