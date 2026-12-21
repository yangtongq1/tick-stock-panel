@echo off
chcp 65001 >nul
rem ============================================================
rem  tick-stock-panel status query (double-click, read-only)
rem  ports / process / dist / HTTP probe / data freshness
rem  backend: scripts\status.ps1
rem ============================================================
setlocal
set "ROOT=%~dp0"
set "PS1=%ROOT%scripts\status.ps1"

echo ============================================================
echo  TSP 状态总览  %date% %time%
echo ============================================================

if not exist "%PS1%" (
  echo [status] 缺少 scripts\status.ps1
  pause
  exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%"
set "EC=%ERRORLEVEL%"

echo.
echo [status] 完成
pause
endlocal & exit /b %EC%
