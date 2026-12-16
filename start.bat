@echo off
rem phoros launcher: double-click to start the logger and the dashboard.
rem First run: creates .venv, installs phoros and makes config.toml from the example.
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo First run: setting up Python environment, this takes a minute...
    python -m venv .venv || goto :nopython
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -e . || goto :failed
)

if not exist "config.toml" (
    copy /y config.example.toml config.toml >nul
    echo Created config.toml from config.example.toml ^(simulated DAQ^).
    echo Edit it to use the real DAQ970A.
)

echo Starting logger...
start "phoros logger" cmd /k ".venv\Scripts\python.exe -m phoros.logger -c config.toml"
timeout /t 3 /nobreak >nul

echo Starting dashboard...
start "phoros dashboard" cmd /k ".venv\Scripts\python.exe -m phoros.dashboard.app -c config.toml"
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
