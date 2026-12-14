@echo off
rem tsp.bat — tick-stock-panel 统一运维入口 (cmd 薄封装)
rem 双击 / 命令行: tsp [子命令]   (无参数 = 状态总览 + 帮助)
setlocal
set "ROOT=%~dp0"
if not exist "%ROOT%tsp.ps1" (
  echo [tsp] tsp.ps1 not found. Run this file from the repo root.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%tsp.ps1" %*
set "EC=%ERRORLEVEL%"
endlocal & exit /b %EC%
