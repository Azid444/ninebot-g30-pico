@echo off
setlocal
pushd "%~dp0" || exit /b 1
if /i "%~1"=="--check" goto check
if not "%~1"=="" goto usage
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1"
goto done
:check
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" -CheckOnly
goto done
:usage
echo Usage: run.cmd [--check]
popd
exit /b 2
:done
set "g30_result=%ERRORLEVEL%"
popd
if "%~1"=="" pause
exit /b %g30_result%
