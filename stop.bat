@echo off
chcp 65001 >nul
rem ============================================================
rem  tick-stock-panel  ()
rem   3018  / 3021  / 3011 dev 
rem   data\ ; ,  Python
rem ============================================================
setlocal
set "ROOT=%~dp0"
set "PS1=%ROOT%scripts\stop-services.ps1"

echo ============================================================
echo  TSP 停止服务  %date% %time%
echo ============================================================

if not exist "%PS1%" (
  echo [stop] 缺少 scripts\stop-services.ps1
  pause
  exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%"
set "EC=%ERRORLEVEL%"

echo.
if "%EC%"=="0" (
  echo [stop] 完成 — 后端/数据源已停止, 数据未动
) else (
  echo [stop] 有进程停止失败 ^(exit %EC%^), 上方有详情
)
pause
endlocal & exit /b %EC%
