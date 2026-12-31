@echo off
setlocal
set "SSLKEYLOGFILE="
cd /d "%~dp0"

set "PYW="
if exist "C:\Users\apie2\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\pythonw.exe" set "PYW=C:\Users\apie2\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\pythonw.exe"
if not defined PYW if exist "%LOCALAPPDATA%\Microsoft\WindowsApps\pythonw.exe" set "PYW=%LOCALAPPDATA%\Microsoft\WindowsApps\pythonw.exe"
if not defined PYW for /f "delims=" %%i in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%i"
if not defined PYW set "PYW=pythonw"

start "OpenHive" "%PYW%" "%~dp0run_hivemind.py"
endlocal
