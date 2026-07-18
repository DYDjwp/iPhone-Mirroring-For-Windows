@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "VENV=runtime\venv"
set "PYLAUNCH="

rem Prefer a mature CPython for multimedia bindings. Fall back to the newest
rem installed version when 3.12/3.13 are unavailable.
py -3.12 -c "import sys" >nul 2>nul && set "PYLAUNCH=py -3.12"
if not defined PYLAUNCH py -3.13 -c "import sys" >nul 2>nul && set "PYLAUNCH=py -3.13"
if not defined PYLAUNCH py -3.14 -c "import sys" >nul 2>nul && set "PYLAUNCH=py -3.14"
if not defined PYLAUNCH py -3 -c "import sys" >nul 2>nul && set "PYLAUNCH=py -3"

if not defined PYLAUNCH (
    echo Python 3 was not found. Install Python 3.12, 3.13, or 3.14 first.
    pause
    exit /b 1
)

if not exist "%VENV%\Scripts\python.exe" (
    echo Creating IMFW environment with %PYLAUNCH% ...
    %PYLAUNCH% -m venv "%VENV%" || goto :error
    "%VENV%\Scripts\python.exe" -m pip install --upgrade pip || goto :error
    "%VENV%\Scripts\python.exe" -m pip install -r requirements.txt || goto :error
)

set "PYTHONFAULTHANDLER=1"
"%VENV%\Scripts\python.exe" main.py
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo Program exited with code %RC%.
echo Diagnostic files are in: %CD%\diagnostics
pause
exit /b %RC%

:error
echo.
echo Environment initialization failed. See the message above.
pause
exit /b 1
