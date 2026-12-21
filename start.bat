@echo off
chcp 65001 >nul
rem ============================================================
rem  tick-stock-panel  ()
rem  : ++, 
rem  - : 
rem  - : venv  uv sync, uv 
rem  -  3018  (frontend\dist)
rem ============================================================
setlocal
set "ROOT=%~dp0"

echo ============================================================
echo  TSP 一键启动  %date% %time%
echo ============================================================

rem ---- 1.  3018 (+API ) ----
echo.
echo [1/3] 后端 3018 ...
call "%ROOT%start-backend.bat" -no-pause
if errorlevel 1 goto fail

rem ---- 2.  3021 ----
echo.
echo [2/3] 数据源 3021 ...
call "%ROOT%start-aksource.bat" -no-pause
if errorlevel 1 goto fail

rem ---- 3.  +  ----
echo.
echo [3/3] 自检 ...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ok=$true; foreach ($p in @(@(3018,'backend'), @(3021,'aksource'))) { $c = Get-NetTCPConnection -State Listen -LocalPort $p[0] -ErrorAction SilentlyContinue | Select-Object -First 1; if ($c) { Write-Host ('  [' + $p[1] + ' ' + $p[0] + '] listening, PID ' + $c.OwningProcess) -ForegroundColor Green } else { Write-Host ('  [' + $p[1] + ' ' + $p[0] + '] NOT listening') -ForegroundColor Red; $ok=$false } }; if (-not $ok) { exit 1 }"
if errorlevel 1 (
  echo [start] 服务未全部就绪, 见上方红色项
  goto fail_soft
)

echo.
echo [start] 全部就绪:
echo    页面/API:  http://127.0.0.1:3018
echo    数据源:    http://127.0.0.1:3021
start "" http://127.0.0.1:3018
echo [start] 完成
pause
endlocal & exit /b 0

:fail
echo.
echo [start] 失败 — 见上方日志尾部
pause
endlocal & exit /b 1

:fail_soft
echo.
echo [start] 自检未通过, 浏览器未打开
pause
endlocal & exit /b 1
