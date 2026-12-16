@echo off
setlocal
cd /d "%~dp0" || exit /b 1
py -3.14 -I -c "import sys;assert sys.version_info[:2]==(3,14) and sys.maxsize>2**32" || (echo Install Python 3.14 x64 with py launcher first. & goto fail)
if not exist ".venv\Scripts\python.exe" py -3.14 -I -m venv .venv
if errorlevel 1 goto fail
".venv\Scripts\python.exe" -I -m pip install -r requirements.txt || goto fail
".venv\Scripts\python.exe" -I -m pip check || goto fail
".venv\Scripts\python.exe" -I -B -c "import sys,google_auth_oauthlib.flow;assert sys.version_info[:2]==(3,14) and sys.maxsize>2**32" || goto fail
echo Installed. Owner: run SETUP_PRIVATE.bat next.
pause
exit /b 0
:fail
echo RoboCraft stopped. Check README.md. No automatic simulation.
pause
exit /b 1
