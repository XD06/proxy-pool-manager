@echo off
setlocal
chcp 65001 >nul
set "PPM_BAT_INVOKER=1"
set "PS_EXE=powershell"
where powershell >nul 2>&1 || set "PS_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
"%PS_EXE%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-windows.ps1" %*
exit /b %ERRORLEVEL%
