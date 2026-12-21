@echo off
chcp 65001 >nul
rem ============================================================
rem  tick-stock-panel  (, +)
rem  K/enriched , 
rem ============================================================
setlocal
set "ROOT=%~dp0"

echo ============================================================
echo  TSP 数据自检  %date% %time%
echo ============================================================

rem : /HTTP///  tsp doctor 
call "%ROOT%tsp.bat" doctor

echo.
echo [health] 完成 — doctor 结果见上
pause
endlocal & exit /b 0
