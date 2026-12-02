# =====================================================================
# TSP 守护计划任务一键注册 (setup-keeper.bat 的实现)
#
# 注册四个计划任务 (幂等, 重复运行 = 覆盖更新):
#   TSP-aksource-keeper: 每 5 分钟检查拉起 aksource (3021)
#   TSP-backend-keeper:   每 5 分钟检查拉起后端 (3018)
#   TSP-git-sync:         每天 16:45 / 17:45 / 19:00 commit+push 数据到 GitHub
#   TSP-fix-financial:    每天 20:00 检测+补录财务缺口 (只读检测, 有缺口才补)
#
# 动机: 普通方式启动的服务进程归终端/会话所有, 终端关闭或机器重启后
# 不会自动恢复; 计划任务归属 Task Scheduler 服务, 掉线即补、开机自愈。
#
# 2026-12-02 升级: aksource/backend 守护从「每天 1~2 个检查点」改为
# 「每 5 分钟自愈」——此前服务盘中挂掉后要等到次日开盘前才被拉起,
# 造成财报/除权因子/行情补录整段停摆。5 分钟自愈把停摆窗口压到 5 分钟。
# 注: stop.bat / stop-clean.bat 会自动清理本脚本注册的 TSP-* 任务。
# =====================================================================
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$py = Join-Path $Root "backend\.venv\Scripts\python.exe"

Write-Host "[setup-keeper] 仓库根: $Root" -ForegroundColor Cyan

if (-not (Test-Path $py)) {
  Write-Host "[setup-keeper] backend venv 不存在 ($py)" -ForegroundColor Red
  Write-Host "  先双击 start.bat (自动装依赖) 再运行本脚本"
  exit 1
}

# ---- 每 5 分钟自愈触发器 (重复约 10 年 = 长期常驻) ----
$guardTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date) `
  -RepetitionInterval (New-TimeSpan -Minutes 5) `
  -RepetitionDuration (New-TimeSpan -Days 3650)
$bootTrigger = New-ScheduledTaskTrigger -AtStartup
# 守护任务设置: 错过立即补跑 + 单次最多 5 分钟 + 任务失败自动重启
$guardSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

# ---- aksource keeper: 每 5 分钟 ----
$a1 = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Root\scripts\start-aksource.ps1`""
Register-ScheduledTask -TaskName 'TSP-aksource-keeper' -Action $a1 `
  -Trigger $bootTrigger,$guardTrigger -Settings $guardSettings `
  -Description 'tick-stock-panel aksource 3021 守护: 每5分钟检查, 掉线即补 (2026-12-02 升级为自愈)' -Force | Out-Null
Write-Host "[setup-keeper] 已注册 TSP-aksource-keeper (每 5 分钟自愈)" -ForegroundColor Green

# ---- backend keeper: 每 5 分钟 ----
$a2 = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Root\scripts\start-backend.ps1`""
Register-ScheduledTask -TaskName 'TSP-backend-keeper' -Action $a2 `
  -Trigger $bootTrigger,$guardTrigger -Settings $guardSettings `
  -Description 'tick-stock-panel backend 3018 守护: 每5分钟检查, 掉线即补 (2026-12-02 升级为自愈)' -Force | Out-Null
Write-Host "[setup-keeper] 已注册 TSP-backend-keeper (每 5 分钟自愈)" -ForegroundColor Green

# ---- git sync: 16:45 / 17:45 / 19:00 (盘后管道跑完后 commit+push 数据到 GitHub) ----
$a3 = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$Root\scripts\git-sync.ps1`""
$t3a = New-ScheduledTaskTrigger -Daily -At '16:45'
$t3b = New-ScheduledTaskTrigger -Daily -At '17:45'
$t3c = New-ScheduledTaskTrigger -Daily -At '19:00'
$s3 = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName 'TSP-git-sync' -Action $a3 -Trigger $t3a,$t3b,$t3c `
  -Settings $s3 -Description 'tick-stock-panel 数据同步: 盘后管道跑完后 commit+push 到 GitHub (幂等, 失败下次自动补)' -Force | Out-Null
Write-Host "[setup-keeper] 已注册 TSP-git-sync (每天 16:45 / 17:45 / 19:00)" -ForegroundColor Green

# ---- fix-financial: 每天 20:00 检测+补录财务缺口 ----
$a4 = New-ScheduledTaskAction -Execute $py `
  -Argument "`"$Root\scripts\fix_financial.py`" run" -WorkingDirectory $Root
$t4 = New-ScheduledTaskTrigger -Daily -At '20:00'
$s4 = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 3)
Register-ScheduledTask -TaskName 'TSP-fix-financial' -Action $a4 -Trigger $t4 `
  -Settings $s4 -Description 'tick-stock-panel 财务数据: 每天20:00 检测缺口(覆盖+净利同比), 有缺口才同步补录+补算净利同比+验证' -Force | Out-Null
Write-Host "[setup-keeper] 已注册 TSP-fix-financial (每天 20:00)" -ForegroundColor Green

# ---- 立即各跑一次, 把没起的服务拉起来 ----
Write-Host "[setup-keeper] 立即执行一次自检..." -ForegroundColor Cyan
Start-ScheduledTask -TaskName 'TSP-aksource-keeper'
Start-ScheduledTask -TaskName 'TSP-backend-keeper'
Start-Sleep -Seconds 10

$aks = Get-NetTCPConnection -LocalPort 3021 -State Listen -ErrorAction SilentlyContinue
$bkd = Get-NetTCPConnection -LocalPort 3018 -State Listen -ErrorAction SilentlyContinue
if ($aks) { Write-Host "[setup-keeper] aksource 3021 运行中 (PID $($aks[0].OwningProcess))" -ForegroundColor Green }
else { Write-Host "[setup-keeper] aksource 3021 未监听 (5 分钟内自动重试; 手动查 data\logs\aksource.log)" -ForegroundColor Yellow }
if ($bkd) { Write-Host "[setup-keeper] backend 3018 运行中 (PID $($bkd[0].OwningProcess))" -ForegroundColor Green }
else { Write-Host "[setup-keeper] backend 3018 未监听 (5 分钟内自动重试; 手动查 data\logs\backend.log)" -ForegroundColor Yellow }

Write-Host ""
Write-Host "[setup-keeper] 完成。以后开机/掉线 5 分钟内自动恢复, 无需手动干预。" -ForegroundColor Cyan
