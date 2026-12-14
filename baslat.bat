@echo off
REM GRAVES Satellite Echo Identifier - Windows launcher
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
echo Checking dependencies...
%PY% -m pip install --quiet --upgrade --disable-pip-version-check --no-warn-script-location -r requirements.txt
if errorlevel 1 (
    echo.
    echo Dependency installation failed. See the messages above.
    pause
    exit /b 1
)
echo Starting GRAVES Satellite Echo Identifier...
%PY% graves_sat_id.py
if errorlevel 1 pause
