@echo off
setlocal
set "SSLKEYLOGFILE="
cd /d "%~dp0"
set "PY="
if exist "C:\Users\apie2\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\python.exe" set "PY=C:\Users\apie2\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe" set "PY=%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe"
if not defined PY for /f "delims=" %%i in ('where python 2^>nul') do if not defined PY set "PY=%%i"
if not defined PY set "PY=python"
echo Starting OpenHive debug launcher...
"%PY%" "%~dp0run_hivemind.py"
echo.
echo Exit code: %ERRORLEVEL%
echo Log (if created): %USERPROFILE%\.openhive\logs\launcher_error.log
pause
endlocal
