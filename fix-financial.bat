@echo off
setlocal
cd /d "%~dp0.."

set "PY=backend\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [fix-financial] backend venv not found: %PY%
  echo   run start.bat first
  pause
  exit /b 1
)

"%PY%" scripts\fix_financial.py %*

echo.
echo [fix-financial] done. press any key to close...
pause >nul
endlocal
