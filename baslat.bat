@echo off
cd /d "%~dp0"
set "PY=python"
where py >nul 2>nul && set "PY=py -3"
echo Paketler kontrol ediliyor...
%PY% -m pip install --upgrade -r requirements.txt
%PY% graves_sat_id.py
pause
