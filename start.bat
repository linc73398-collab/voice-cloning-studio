@echo off
setlocal
pushd "%~dp0" || goto :invalid
chcp 65001 >nul
if not exist "scripts\windows-launch.ps1" goto :incomplete
if /i "%~1"=="--port" goto :legacy_port
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%CD%\scripts\windows-launch.ps1" -Mode Start %*
set "STUDIO_EXIT=%ERRORLEVEL%"
goto :done
:legacy_port
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%CD%\scripts\windows-launch.ps1" -Mode Start -Port "%~2"
set "STUDIO_EXIT=%ERRORLEVEL%"
goto :done
:incomplete
echo Extract the complete ZIP to a folder before running this file.
set "STUDIO_EXIT=1"
:done
popd
if "%STUDIO_EXIT%"=="0" exit /b 0
if not defined VOICE_STUDIO_NONINTERACTIVE pause
exit /b %STUDIO_EXIT%
:invalid
echo Cannot open the workbench folder. Extract the ZIP to a writable folder.
if not defined VOICE_STUDIO_NONINTERACTIVE pause
exit /b 1
