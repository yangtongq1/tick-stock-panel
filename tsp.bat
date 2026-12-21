@echo off
chcp 65001 >nul
rem tsp.bat  tick-stock-panel  (cmd )
rem  / : tsp []   ( =  + )
setlocal
set "ROOT=%~dp0"
if not exist "%ROOT%tsp.ps1" (
  echo [tsp] tsp.ps1 not found. Run this file from the repo root.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%tsp.ps1" %*
set "EC=%ERRORLEVEL%"

rem  (/) , 
if "%~1"=="" pause
endlocal & exit /b %EC%
