@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\windows\launch.ps1" launch paper --window
set "ARB_EXIT=%ERRORLEVEL%"
if not "%ARB_EXIT%"=="0" if not defined ARB_NO_PAUSE pause
exit /b %ARB_EXIT%
