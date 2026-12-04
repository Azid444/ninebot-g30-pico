@echo off
setlocal
pushd "%~dp0" || exit /b 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1"
set "g30_result=%ERRORLEVEL%"
popd
pause
exit /b %g30_result%
