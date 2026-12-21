@echo off
chcp 65001 >nul
rem ============================================================
rem  tick-stock-panel  ()
rem  - : 
rem  - : venv  uv sync (uv )
rem  - ; ()
rem ============================================================
setlocal
set "ROOT=%~dp0"
set "PS1=%ROOT%scripts\start-backend.ps1"

if not exist "%PS1%" (
  echo [start-backend] 缺少 scripts\start-backend.ps1
  pause
  exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%"
set "EC=%ERRORLEVEL%"

echo.
if "%EC%"=="0" (
  echo [start-backend] 完成
) else (
  echo [start-backend] 失败 ^(exit %EC%^) — 排查 data\logs\backend.log
  echo 最近日志:
  powershell -NoProfile -Command "if (Test-Path '%ROOT%data\logs\backend.log') { Get-Content '%ROOT%data\logs\backend.log' -Tail 15 }"
)
if not "%~1"=="-no-pause" pause
endlocal & exit /b %EC%
