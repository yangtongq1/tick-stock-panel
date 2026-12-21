# =====================================================================
# stop-services.ps1 — 停止 TSP 服务 (stop.bat 底层)
# 只杀本仓库的进程, 不误伤系统其他 Python/Node
# =====================================================================
$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
$Root = Split-Path -Parent $Root   # scripts\ -> 仓库根
$Root = $Root.TrimEnd('\')

$aks = Join-Path $Root 'aksource'
$killed = @()

# 1. 命令行特征匹配 (uvicorn 后端 + vite dev 前端)
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.CommandLine -and (($_.CommandLine -match 'uvicorn app\.main:app') -or ($_.CommandLine -match 'vite(\.js|\s)'))
} | ForEach-Object {
    $killed += [string]$_.ProcessId
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

# 2. aksource server.py (路径限定)
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.CommandLine -and ($_.CommandLine -match 'server\.py') -and ($_.CommandLine -like "*$aks*")
} | ForEach-Object {
    $killed += [string]$_.ProcessId
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

if ($killed.Count -gt 0) {
    Write-Host "[stop] 已停止进程: $($killed -join ', ')" -ForegroundColor Green
} else {
    Write-Host "[stop] 无运行中的 TSP 进程" -ForegroundColor Green
}

# 3. 端口兜底清场 (3018 后端 / 3021 aksource / 3011 vite)
Start-Sleep -Milliseconds 800
foreach ($port in 3018, 3021, 3011) {
    $c = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) {
        Write-Host "[stop] 端口 $port 仍占用 (PID $($c.OwningProcess)), 强杀" -ForegroundColor Yellow
        Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "[stop] 服务已停止。数据 data\ 未动。" -ForegroundColor Green
exit 0
