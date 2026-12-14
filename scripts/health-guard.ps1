# =====================================================================
# TSP 本地健康守护 (mem-health-guard)
#
# 与云端 tsp-mem-guard 同思路, 适配本地环境:
#   1. HTTP 探活: 3018 /api/health (或 /) 5s 超时 → 假死判定
#      (端口监听但 hang 死的场景, 纯端口检查覆盖不到 — 云端 11-30 故障同款)
#   2. 内存水位: 可用 < 2GB 且 backend RSS > 4GB → 内存泄漏判定
#      (本地 24G 内存, 正常 enriched 常驻 ~2G, 超 4G 视为异常增长)
#   3. 触发动作: 记录现场 → 重启 backend (复用 start-backend.ps1 幂等逻辑)
#   4. 冷却: 1 小时内不重复触发 (latch 文件)
#
# 挂载: 计划任务 TSP-health-guard, 每 5 分钟一次
# 日志: data\logs\health-guard.log
# =====================================================================
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$LogDir = Join-Path $Root "data\logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Force -Path $LogDir | Out-Null }
$Log = Join-Path $LogDir "health-guard.log"
$Latch = Join-Path $env:TEMP "tsp-health-guard.latch"
$CooldownMin = 60
$stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

function Write-Log($msg) {
  Add-Content -Path $Log -Value "[$stamp] $msg" -Encoding UTF8
}

# ---- backend 必须在监听才管 (服务停了交给 backend-keeper) ----
$port = Get-NetTCPConnection -State Listen -LocalPort 3018 -ErrorAction SilentlyContinue
if (-not $port) { exit 0 }

# ---- 冷却检查 ----
if (Test-Path $Latch) {
  $age = (Get-Date) - (Get-Item $Latch).LastWriteTime
  if ($age.TotalMinutes -lt $CooldownMin) { exit 0 }
}

# ---- 检测 1: HTTP 探活 (假死判定) ----
# /api/settings: 轻量无副作用, 必然走后端逻辑 (前端 SPA fallback 的 / 会
# 200 但不代表 API 健康; health 专用端点本项目没有)
$httpDead = $false
try {
  $resp = Invoke-WebRequest -Uri "http://127.0.0.1:3018/api/settings" `
    -TimeoutSec 5 -UseBasicParsing -ErrorAction Stop
  if ($resp.StatusCode -ne 200) { $httpDead = $true }
} catch {
  $httpDead = $true
}

# ---- 检测 2: 内存水位 ----
$os = Get-CimInstance Win32_OperatingSystem
$availGB = [math]::Round($os.FreePhysicalMemory / 1MB, 1)
$backendProc = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -match "uvicorn app\.main:app" } |
  ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue } |
  Sort-Object WorkingSet64 -Descending | Select-Object -First 1
$rssMB = if ($backendProc) { [math]::Round($backendProc.WorkingSet64 / 1MB) } else { 0 }
$memLeak = ($availGB -lt 2.0 -and $rssMB -gt 4096)

if (-not $httpDead -and -not $memLeak) { exit 0 }

# ---- 触发: 记录现场 → 重启 ----
$reason = if ($httpDead) { "HTTP 探活失败 (假死)" } else { "内存水位异常 (可用 ${availGB}GB, backend RSS ${rssMB}MB)" }
Write-Log "触发重启: $reason"
Add-Content -Path $Log -Value "===== $stamp 现场快照 =====" -Encoding UTF8
Add-Content -Path $Log -Value ("内存: 总 {0:N1}GB / 可用 {1:N1}GB; backend RSS {2}MB" -f `
  ($os.TotalVisibleMemorySize/1MB), $availGB, $rssMB) -Encoding UTF8
Get-Process | Where-Object { $_.ProcessName -match "python|node" } |
  Sort-Object WorkingSet64 -Descending | Select-Object -First 6 | ForEach-Object {
    Add-Content -Path $Log -Value ("  {0} pid={1} RSS={2}MB" -f $_.ProcessName, $_.Id, [math]::Round($_.WorkingSet64/1MB)) -Encoding UTF8
  }

Set-Content -Path $Latch -Value (Get-Date)
# 杀掉假死进程 (端口占用时 start-backend 会跳过, 必须先杀)
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -match "uvicorn app\.main:app" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
# 等端口真正释放 (杀进程到端口释放有延迟, 不等会撞上 start-backend 的跳过判定)
$waited = 0
while ($waited -lt 15) {
  Start-Sleep -Seconds 1
  if (-not (Get-NetTCPConnection -State Listen -LocalPort 3018 -ErrorAction SilentlyContinue)) { break }
  $waited++
}
if ($waited -ge 15) { Write-Log "警告: 杀进程后 15s 端口 3018 仍被占用" }

# 复用仓库幂等启动器拉起
$env:NO_PROXY = "127.0.0.1,localhost,::1"
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root "scripts\start-backend.ps1") | Out-Null
Start-Sleep -Seconds 15

# 探活确认 (不只看端口, 与检测同口径 — 防止"拉起但没就绪"的假成功)
try {
  $resp = Invoke-WebRequest -Uri "http://127.0.0.1:3018/api/settings" -TimeoutSec 10 -UseBasicParsing -ErrorAction Stop
  Write-Log "重启完成, 探活通过 (HTTP $($resp.StatusCode))"
} catch {
  $port2 = Get-NetTCPConnection -State Listen -LocalPort 3018 -ErrorAction SilentlyContinue
  if ($port2) {
    Write-Log "重启完成, 3018 已监听 (PID $($port2[0].OwningProcess)) 但探活未通过, 可能仍在启动中"
  } else {
    Write-Log "警告: 重启后 3018 仍未监听, 请人工检查 data\logs\backend.log"
  }
}
