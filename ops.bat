@echo off
chcp 65001 >nul
rem =====================================================================
rem  TSP 运维控制台 (所有运维操作统一入口)
rem
rem  把启动/停止/补数据/注册守护 这些 bat 归到一个菜单里,
rem  双击本文件即可按序号操作, 不用记文件名。
rem =====================================================================
setlocal
set "ROOT=%~dp0"

:menu
cls
echo.
echo  ==============================================
echo    TSP 运维控制台
echo  ==============================================
echo    [1] 启动全部服务 (装依赖 + 起服务)
echo    [2] 只启动后端
echo    [3] 补日K数据 (fix-data)
echo    [4] 补财务数据 (fix-financial)
echo    [5] 注册守护任务 (setup-keeper)
echo    [6] 停止服务
echo    [7] 停止并清理
echo    [0] 退出
echo  ==============================================
echo.
set /p "opt=请输入序号: "

if "%opt%"=="1" call "%ROOT%start.bat"
if "%opt%"=="2" call "%ROOT%start-backend.bat"
if "%opt%"=="3" call "%ROOT%fix-data.bat"
if "%opt%"=="4" call "%ROOT%fix-financial.bat"
if "%opt%"=="5" call "%ROOT%setup-keeper.bat"
if "%opt%"=="6" call "%ROOT%stop.bat"
if "%opt%"=="7" call "%ROOT%stop-clean.bat"
if "%opt%"=="0" goto :eof

goto menu
endlocal
