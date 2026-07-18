@echo off
setlocal
cd /d "%~dp0"
if not exist diagnostics (
  echo No diagnostics folder exists yet.
  pause
  exit /b 1
)
for /f "tokens=1-4 delims=/ " %%a in ("%date%") do set DS=%%a%%b%%c%%d
set TS=%time::=%
set TS=%TS:.=%
set TS=%TS: =0%
set OUT=UxPlay_diagnostics_%DS%_%TS%.zip
powershell -NoProfile -ExecutionPolicy Bypass -Command "Compress-Archive -Path '.\diagnostics\*' -DestinationPath '.\%OUT%' -Force"
if errorlevel 1 (
  echo Failed to create archive.
  pause
  exit /b 1
)
echo Created: %CD%\%OUT%
explorer /select,"%CD%\%OUT%"
pause
