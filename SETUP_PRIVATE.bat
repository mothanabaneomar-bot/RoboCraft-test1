@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (echo Run INSTALL.bat first. & goto fail)
echo Owner setup: manual entry or optional .env import. Never enter Gmail passwords.
".venv\Scripts\python.exe" -I -B tools\judge.py setup || goto fail
exit /b 0
:fail
echo RoboCraft stopped. Check README.md. No automatic simulation.
pause
exit /b 1
