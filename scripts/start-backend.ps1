# scripts/start-backend.ps1 — 后端 3018 持久启动器 (tsp backend / 计划任务 TSP-backend-keeper 共用)
# 只管把后端 3018 拉起来 (幂等)。自愈: venv 缺失自动 uv sync (uv 缺失自动装)。
# 不启动数据源、不打开浏览器 (数据源由 scripts/start-aksource.ps1 负责)。
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
# ==== 主目录标签：默认拉主目录，防止从 worktree/副本误启动 ====
$PrimaryHome = 'C:\Users\admin\WorkBuddy\2026-11-13-14-08-19\tick-stock-panel'
if ($Root -ine $PrimaryHome) {
    Write-Warning "[tsp] 检测到非主目录启动: $Root"
    Write-Warning "[tsp] 已自动切换到主目录: $PrimaryHome"
    $Root = $PrimaryHome
    Set-Location $Root
}
$env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
$logDir = Join-Path $Root 'data\logs'
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Force -Path $logDir | Out-Null }
$env:NO_PROXY = '127.0.0.1,localhost,::1'

function Invoke-Native($File, $ArgList) {
  # PS 5.1 下原生命令 stderr 会被 $ErrorActionPreference=Stop 拦成错误, 经 cmd /c
  # 包一层后由 $LASTEXITCODE 判断成败 (uv/winget 常把进度写到 stderr)
  $args = ($ArgList | ForEach-Object { if ($_ -match '\s') { "`"$_`"" } else { $_ } }) -join ' '
  cmd /c "`"$File`" $args 2>&1" | ForEach-Object { "$_" }
  if ($LASTEXITCODE -ne 0) { throw "命令失败 (exit $LASTEXITCODE): $File $args" }
}

# ---- 端口已占 (运行中/启动中) → 直接跳过 ----
if (Get-NetTCPConnection -State Listen -LocalPort 3018 -ErrorAction SilentlyContinue) {
  Write-Host '[tsp] 后端 3018 已在运行' -ForegroundColor Green
  exit 0
}

# ---- 依赖自愈: venv 缺失则 uv sync; uv 缺失则先装 ----
$py = Join-Path $Root 'backend\.venv\Scripts\python.exe'
if (-not (Test-Path $py)) {
  Write-Host '[tsp] 后端依赖未安装, 自动安装 (首次约 1-2 分钟)...'
  if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
      Invoke-Native winget @('install','--id=astral-sh.uv','--accept-source-agreements','--accept-package-agreements','--silent')
    } else {
      Invoke-Native powershell @('-NoProfile','-ExecutionPolicy','Bypass','-Command',
        "Invoke-WebRequest -Uri https://astral.sh/uv/install.ps1 -UseBasicParsing | Invoke-Expression")
    }
    $env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw 'uv 安装失败' }
  }
  Push-Location (Join-Path $Root 'backend')
  Invoke-Native uv @('sync','--python','3.12')
  Pop-Location
}
if (-not (Test-Path (Join-Path $Root '.env'))) { Copy-Item (Join-Path $Root '.env.example') (Join-Path $Root '.env') }

# ---- 拉起后端 (cmd start 派生分离进程: 不随窗口关闭终止, 避开 Start-Process 代理变量坑) ----
Write-Host '[tsp] 启动后端 3018 ...'
$envf = Join-Path $Root '.env'
Push-Location (Join-Path $Root 'backend')
cmd /c "start /min `"tsp-backend`" cmd /c `"`"$py`" -m uvicorn app.main:app --env-file `"$envf`" --host 0.0.0.0 --port 3018 >> `"$logDir\backend.log`" 2>&1`"" | Out-Null
Pop-Location

# ---- 等就绪 ----
$ProgressPreference = 'SilentlyContinue'
Write-Host '[tsp] 等待后端就绪' -NoNewline
$ready = $false
foreach ($i in 1..60) {
  try {
    Invoke-WebRequest -Uri 'http://127.0.0.1:3018/api/capabilities' -UseBasicParsing -TimeoutSec 3 | Out-Null
    $ready = $true; break
  } catch {
    if ($_.Exception.Response -ne $null) { $ready = $true; break }
  }
  Write-Host '.' -NoNewline
  Start-Sleep -Seconds 2
}
Write-Host ''
if (-not $ready) {
  Write-Host '[tsp] 后端 120s 未就绪, 最近日志 (data\logs\backend.log):' -ForegroundColor Red
  if (Test-Path (Join-Path $logDir 'backend.log')) { Get-Content (Join-Path $logDir 'backend.log') -Tail 15 | ForEach-Object { Write-Host "  $_" -ForegroundColor DarkGray } }
  Write-Host ''
  Write-Host '[tsp] 疑似僵死: 运行 tsp stop 后再试' -ForegroundColor Yellow
  exit 1
}
$l = Get-NetTCPConnection -State Listen -LocalPort 3018 -ErrorAction SilentlyContinue | Select-Object -First 1
Write-Host "[tsp] 后端就绪 (PID $($l.OwningProcess)) → http://localhost:3018" -ForegroundColor Green
