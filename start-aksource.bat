@echo off
chcp 65001 >nul
rem ============================================================
rem  tick-stock-panel  3021  ()
rem  - : 
rem  -  backend venv ( start-backend.bat)
rem ============================================================
setlocal
set "ROOT=%~dp0"
set "PS1=%ROOT%scripts\start-aksource.ps1"

if not exist "%PS1%" (
  echo [start-aksource] 缺少 scripts\start-aksource.ps1
  pause
  exit /b 1
)

rem venv  (aksource )
if not exist "%ROOT%backend\.venv\Scripts\python.exe" (
  echo [start-aksource] backend venv 缺失, 先运行 start-backend.bat 安装依赖
  pause
  exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%"
set "EC=%ERRORLEVEL%"

echo.
if "%EC%"=="0" (
  echo [start-aksource] 完成 → http://localhost:3021
) else (
  echo [start-aksource] 失败 ^(exit %EC%^) — 排查 data\logs\aksource.log
  powershell -NoProfile -Command "if (Test-Path '%ROOT%data\logs\aksource.log') { Get-Content '%ROOT%data\logs\aksource.log' -Tail 10 }"
)
if not "%~1"=="-no-pause" pause
endlocal & exit /b %EC%
