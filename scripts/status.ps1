# =====================================================================
# status.ps1 — TSP 状态总览 (status.bat 底层, 只读)
# 端口 / 进程 / 前端 dist / HTTP 探活 / 数据新鲜度 / 管道调度
# =====================================================================
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$Root = Split-Path -Parent $PSScriptRoot   # scripts\ -> repo root
$B = 'http://127.0.0.1:3018'
$env:NO_PROXY = '127.0.0.1,localhost,::1'

function Get-PortPid($Port) {
    $c = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return $c.OwningProcess }
}

Write-Host '=== 服务进程 ===' -ForegroundColor Cyan
$bp = Get-PortPid 3018
if ($bp) { Write-Host ("  后端 3018    运行中 (PID {0})  {1}" -f $bp, $B) -ForegroundColor Green }
else     { Write-Host '  后端 3018    未运行' -ForegroundColor Red }

$ap = Get-PortPid 3021
if ($ap) { Write-Host ("  数据源 3021  运行中 (PID {0})" -f $ap) -ForegroundColor Green }
else     { Write-Host '  数据源 3021  未运行' -ForegroundColor Red }

$dist = Test-Path (Join-Path $Root 'frontend\dist\index.html')
if ($dist) { Write-Host '  前端 dist    已构建 (后端直接伺服)' -ForegroundColor Green }
else       { Write-Host '  前端 dist    缺失 (tsp build)' -ForegroundColor Yellow }

Write-Host ''
Write-Host '=== HTTP 探活 ===' -ForegroundColor Cyan
foreach ($u in @(@("$B/api/capabilities", '后端 API'), @('http://127.0.0.1:3021/realtime', '数据源实时'))) {
    try {
        Invoke-WebRequest -Uri $u[0] -UseBasicParsing -TimeoutSec 4 | Out-Null
        Write-Host ("  [{0}] OK" -f $u[1]) -ForegroundColor Green
    } catch {
        Write-Host ("  [{0}] 无响应" -f $u[1]) -ForegroundColor Red
    }
}

Write-Host ''
Write-Host '=== 数据新鲜度 ===' -ForegroundColor Cyan
$daily = @(Get-ChildItem (Join-Path $Root 'data\kline_daily') -Directory -Filter 'date=*' -ErrorAction SilentlyContinue).Count
$enr = @(Get-ChildItem (Join-Path $Root 'data\kline_daily_enriched') -Directory -Filter 'date=*' -ErrorAction SilentlyContinue).Count
$d = Get-ChildItem (Join-Path $Root 'data\kline_daily') -Directory -Filter 'date=*' -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
$latest = if ($d) { $d.Name -replace '^date=', '' } else { '—' }
Write-Host ("  日K {0} 天 / enriched {1} 天  最新 {2}" -f $daily, $enr, $latest)

if ($bp) {
    Write-Host ''
    Write-Host '=== 盘后管道调度 ===' -ForegroundColor Cyan
    try {
        $st = Invoke-RestMethod -Uri "$B/api/status" -TimeoutSec 8
        Write-Host ("  上次管道完成  {0}" -f $st.last_pipeline_run)
        Write-Host ("  指标就绪      {0}" -f $(if ($st.indicators_ready) { '是' } else { '否 (预热中)' }))
    } catch {
        Write-Host '  管道状态查询失败' -ForegroundColor Yellow
    }
}
exit 0
