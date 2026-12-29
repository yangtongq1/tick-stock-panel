# =====================================================================
# tsp.ps1 — tick-stock-panel 统一运维入口
#
# 把「前端启动/后端启动/检查数据/建立索引/数据源接口/取数/进程保护/每日清算」
# 收敛成一套子命令, 底层复用 scripts/ 下已有脚本, 不再维护一堆 .bat 转发文件。
#
# 用法 (PowerShell):  .\tsp.ps1 <子命令>
# 用法 (cmd 双击):     tsp.bat <子命令>   (或不带参数看状态总览+帮助)
#
# 子命令:
#   (无参数)   状态总览 + 帮助
#   start      一键启动 (装依赖/下数据快照/起双服务/自检/开浏览器)
#   stop       停止全部服务 (后端/数据源/dev 前端)
#   clean      深度清理 (停止 + 移除计划任务 + 删 venv)
#   restart    停止后重新一键启动
#   status     端口 / 进程 / 数据新鲜度 / 管道调度
#   backend    只启动后端 3018 (自愈装依赖)
#   source     只启动数据源 3021
#   data       检查 + 补日K缺口 (复用 scripts/fix-data.ps1)
#   index      触发盘后管道重建 enriched 指标 (轮询到完成)
#   guard      注册/更新进程守护计划任务 (复用 scripts/setup-keeper.ps1)
#   daily      每日清算编排: 补数据 → 管道 → git 同步 → 财务补录 → 快照上传
#   snapshot   打包数据快照并上传腾讯云 (nginx 分发, clone 即得)
#   sync       数据 commit+push 到 GitHub (复用 scripts/git-sync.ps1)
#   financial  财务缺口检测+补录 (复用 scripts/fix_financial.py)
#   logs       看日志 (logs [backend|source|git|guard])
#   doctor     全链路体检
#   build      重建前端产物
#   help       帮助
# =====================================================================
param(
    [Parameter(Position = 0)]
    [string]$Command = '',
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest = @()
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'  # 关闭 Invoke-WebRequest 进度条污染输出
$Root = $PSScriptRoot
# ==== 主目录标签：默认拉主目录，防止从 worktree/副本误启动 ====
$PrimaryHome = 'C:\Users\admin\WorkBuddy\2026-11-13-14-08-19\tick-stock-panel'
if ($Root -ine $PrimaryHome) {
    Write-Warning "[tsp] 检测到非主目录启动: $Root"
    Write-Warning "[tsp] 已自动切换到主目录: $PrimaryHome"
    $Root = $PrimaryHome
    Set-Location $Root
}
$Scripts = Join-Path $Root 'scripts'
$LogDir = Join-Path $Root 'data\logs'
$Py = Join-Path $Root 'backend\.venv\Scripts\python.exe'
$Base = 'http://127.0.0.1:3018'
$env:NO_PROXY = '127.0.0.1,localhost,::1'

function Write-Hdr($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }
function Write-Ok($msg)   { Write-Host "[tsp] $msg" -ForegroundColor Green }
function Write-Warn($msg) { Write-Host "[tsp] $msg" -ForegroundColor Yellow }
function Write-Err($msg)  { Write-Host "[tsp] $msg" -ForegroundColor Red }

function Test-Http($Url, $TimeoutSec = 4) {
    # 有 HTTP 响应 (含 4xx/5xx) 即算存活, 避免因上游数据源抖动误判
    try { Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec | Out-Null; return $true }
    catch { return ($_.Exception.Response -ne $null) }
}

function Get-PortPid($Port) {
    $c = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return $c.OwningProcess } else { return $null }
}

# 运行一个底层 .ps1 (独立进程, 输出直通控制台, 失败则中止)
function Invoke-Script($Path, $Args = @()) {
    if (-not (Test-Path $Path)) { Write-Err "缺少底层脚本: $Path"; exit 1 }
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $Path @Args
    if ($LASTEXITCODE -ne 0) { Write-Err "底层脚本失败 (exit $LASTEXITCODE): $Path"; exit $LASTEXITCODE }
}

# 运行底层 Python (backend venv)
function Invoke-Py($PyFile, $Args = @()) {
    if (-not (Test-Path $Py)) { Write-Err "backend venv 缺失: $Py (先跑 tsp start)"; exit 1 }
    & $Py $PyFile @Args
    if ($LASTEXITCODE -ne 0) { Write-Err "脚本失败 (exit $LASTEXITCODE): $PyFile"; exit $LASTEXITCODE }
}

# 探测 Git Bash (执行 .sh 脚本用)
function Get-Bash {
    $c = Get-Command bash -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    foreach ($p in @('C:\Program Files\Git\bin\bash.exe', 'C:\Program Files\Git\usr\bin\bash.exe')) {
        if (Test-Path $p) { return $p }
    }
    return $null
}

# 运行底层 .sh (需 Git Bash; 输出直通, 失败即中止)
function Invoke-Bash($Script, $Args = @()) {
    $bash = Get-Bash
    if (-not $bash) { Write-Err '未找到 bash (需 Git for Windows), 无法执行 .sh'; exit 1 }
    $full = Join-Path $Scripts $Script
    if (-not (Test-Path $full)) { Write-Err "缺少脚本: $full"; exit 1 }
    & $bash $full @Args
    if ($LASTEXITCODE -ne 0) { Write-Err "脚本失败 (exit $LASTEXITCODE): $Script"; exit $LASTEXITCODE }
}

# ---------------------------------------------------------------------
# stop — 停止全部服务 (按命令行匹配, 不误伤其他 Python/Node)
# ---------------------------------------------------------------------
function Stop-Services {
    $killed = @()
    Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and (($_.CommandLine -match 'uvicorn app\.main:app') -or ($_.CommandLine -match 'vite(\.js|\s)'))
    } | ForEach-Object { $killed += [string]$_.ProcessId; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

    $aks = Join-Path $Root 'aksource'
    Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and ($_.CommandLine -match 'server\.py') -and ($_.CommandLine -like "*$aks*")
    } | ForEach-Object { $killed += [string]$_.ProcessId; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

    if ($killed.Count -gt 0) { Write-Ok "已停止进程: $($killed -join ', ')" } else { Write-Ok '无运行中的 TSP 进程' }
    Start-Sleep -Milliseconds 800
    foreach ($port in 3018, 3021, 3011) {
        $pid2 = Get-PortPid $port
        if ($pid2) { Write-Warn "端口 $port 仍占用 (pid $pid2), 强杀"; Stop-Process -Id $pid2 -Force -ErrorAction SilentlyContinue }
    }
    Write-Ok '服务已停止。数据 data\ 未动。'
}

# ---------------------------------------------------------------------
# clean — 深度清理: 停止服务 + 移除 TSP-* 计划任务 + 删除 backend\.venv
# ---------------------------------------------------------------------
function Invoke-Clean {
    Write-Warn '深度清理将移除 TSP-* 计划任务并删除 backend\.venv (数据 data\ 不动)。'
    Stop-Services
    $tasks = Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object { $_.TaskName -like 'TSP-*' }
    if ($tasks) { $tasks | Unregister-ScheduledTask -Confirm:$false; Write-Ok "已移除 $($tasks.Count) 个 TSP-* 计划任务" }
    else { Write-Ok '无 TSP-* 计划任务' }
    $venv = Join-Path $Root 'backend\.venv'
    if (Test-Path $venv) { Remove-Item -Recurse -Force $venv; Write-Ok 'backend\.venv 已删除 (下次 tsp start 自动重建)' }
    Write-Ok '深度清理完成。数据 data\ 未动。'
}

# ---------------------------------------------------------------------
# status — 端口 / 进程 / 数据新鲜度 / 管道调度
# ---------------------------------------------------------------------
function Show-Status {
    Write-Hdr '服务进程'
    $bp = Get-PortPid 3018
    $ap = Get-PortPid 3021
    if ($bp) { Write-Host ("  后端 3018  {0} (PID {1})  {2}" -f '运行中', $bp, $Base) -ForegroundColor Green }
    else     { Write-Host '  后端 3018  未运行' -ForegroundColor Red }
    if ($ap) { Write-Host ("  数据源 3021  运行中 (PID {0})" -f $ap) -ForegroundColor Green }
    else     { Write-Host '  数据源 3021  未运行' -ForegroundColor Red }
    $dist = Test-Path (Join-Path $Root 'frontend\dist\index.html')
    Write-Host ("  前端 dist   {0}" -f ($(if ($dist) { '已构建' } else { '缺失 (tsp build)' }))) -ForegroundColor $(if ($dist) { 'Green' } else { 'Yellow' })

    Write-Hdr '数据新鲜度'
    $daily = @(Get-ChildItem (Join-Path $Root 'data\kline_daily') -Directory -Filter 'date=*' -ErrorAction SilentlyContinue).Count
    $enriched = @(Get-ChildItem (Join-Path $Root 'data\kline_daily_enriched') -Directory -Filter 'date=*' -ErrorAction SilentlyContinue).Count
    $latest = ''
    $d = Get-ChildItem (Join-Path $Root 'data\kline_daily') -Directory -Filter 'date=*' -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
    if ($d) { $latest = $d.Name -replace '^date=', '' }
    Write-Host "  日K分区      $daily 天  最新 $latest"
    Write-Host "  enriched     $enriched 天"

    if ($bp) {
        Write-Hdr '盘后管道调度'
        try {
            $st = Invoke-RestMethod -Uri "$Base/api/status" -TimeoutSec 8
            $last = $st.last_pipeline_run; if (-not $last) { $last = '—' }
            $next = $st.next_pipeline_run; if (-not $next) { $next = '—' }
            Write-Host "  上次管道完成  $last"
            Write-Host "  下次管道触发  $next"
            Write-Host ("  指标就绪      {0}" -f $(if ($st.indicators_ready) { '是' } else { '否 (预热中)' }))
        } catch { Write-Warn '查询管道调度失败 (后端可能未就绪)' }
    }
}

# ---------------------------------------------------------------------
# index — 触发盘后管道重建 enriched, 轮询到完成
# ---------------------------------------------------------------------
function Wait-Job($JobId) {
    $spin = @('|', '/', '-', '\'); $i = 0; $lastLine = ''
    while ($true) {
        try { $job = Invoke-RestMethod -Uri "$Base/api/pipeline/jobs/$JobId" -TimeoutSec 10 }
        catch { Write-Warn "轮询失败: $($_.Exception.Message), 3s 重试"; Start-Sleep 3; continue }
        $line = "{0,3}% [{1}] {2}" -f $job.progress, $job.stage, $job.log[-1]
        if ($line -ne $lastLine) { Write-Host "`r$($spin[$i % 4]) $line" -NoNewline; $lastLine = $line }
        $i++
        if ($job.status -in @('succeeded', 'failed', 'cancelled')) { break }
        Start-Sleep 3
    }
    Write-Host ''
    if ($job.status -eq 'succeeded') { Write-Ok "管道完成, 耗时 $([math]::Round($job.duration_s, 1))s" }
    else { Write-Err "管道结束: $($job.status)  $($job.error)"; Write-Warn "日志: data\logs\backend.log" }
    return $job.status -eq 'succeeded'
}

function Invoke-Index {
    if (-not (Get-PortPid 3018)) { Write-Err '后端未运行, 先 tsp start / tsp backend'; exit 1 }
    Write-Hdr '触发盘后管道 (重建 enriched 指标)'
    $resp = Invoke-RestMethod -Uri "$Base/api/pipeline/run" -Method Post -TimeoutSec 15
    $jobId = $resp.job_id
    if ($resp.reused) { Write-Ok "已有任务在跑, 复用 job $jobId" } else { Write-Ok "任务已创建: $jobId" }
    if (-not (Wait-Job $jobId)) { exit 1 }
}

# ---------------------------------------------------------------------
# snapshot — 打包数据快照并上传腾讯云 (nginx 分发, clone 即得)
# ---------------------------------------------------------------------
function Invoke-Snapshot {
    Write-Hdr '打包数据快照 (data-snapshot.tar.gz)'
    Invoke-Bash 'pack-data-snapshot.sh'
    Write-Hdr '上传快照到腾讯云 (nginx 静态分发)'
    Invoke-Bash 'upload-data-snapshot.sh'
    Write-Ok '快照已打包并上传到 http://111.231.6.13/tsp-snapshot/ 。'
}

# ---------------------------------------------------------------------
# daily — 每日清算编排
# ---------------------------------------------------------------------
function Invoke-Daily {
    Write-Hdr '每日清算 ① 确保服务在线'
    if (-not (Get-PortPid 3018)) { Invoke-Script (Join-Path $Scripts 'start-backend.ps1') }
    if (-not (Get-PortPid 3021)) { Invoke-Script (Join-Path $Scripts 'start-aksource.ps1') }

    Write-Hdr '每日清算 ② 补数据 (日K缺口)'
    Invoke-Script (Join-Path $Scripts 'fix-data.ps1')

    Write-Hdr '每日清算 ③ 重建指标 (盘后管道)'
    Invoke-Index

    Write-Hdr '每日清算 ④ 同步到 GitHub'
    Invoke-Script (Join-Path $Scripts 'git-sync.ps1')

    Write-Hdr '每日清算 ⑤ 财务缺口补录'
    Invoke-Py (Join-Path $Scripts 'fix_financial.py') @('run')

    Write-Hdr '每日清算 ⑥ 打包并上传数据快照'
    Invoke-Snapshot

    Write-Ok '每日清算完成。'
}

# ---------------------------------------------------------------------
# logs — 看日志
# ---------------------------------------------------------------------
function Show-Logs($Which) {
    $map = @{
        'backend'  = 'backend.log'
        'source'   = 'aksource.log'
        'git'      = 'git-sync.log'
        'guard'    = 'health-guard.log'
    }
    if ($Which -and $map.ContainsKey($Which)) { $f = $map[$Which] }
    else { $f = 'backend.log' }
    $path = Join-Path $LogDir $f
    if (-not (Test-Path $path)) { Write-Err "日志不存在: $path"; exit 1 }
    Write-Hdr "tail $path"
    Get-Content $path -Tail 50
}

# ---------------------------------------------------------------------
# doctor — 全链路体检
# ---------------------------------------------------------------------
function Invoke-Doctor {
    $fail = 0
    Write-Hdr '① 端口监听'
    foreach ($p in @(@(3018,'后端'), @(3021,'数据源'))) {
        if (Get-PortPid $p[0]) { Write-Host "  [$($p[1]) $($p[0])] OK" -ForegroundColor Green }
        else { Write-Host "  [$($p[1]) $($p[0])] 未监听" -ForegroundColor Red; $fail++ }
    }

    Write-Hdr '② HTTP 探活 (假死检测)'
    foreach ($u in @(@("$Base/api/capabilities",'后端 API'), @('http://127.0.0.1:3021/realtime','数据源实时'))) {
        if (Test-Http $u[0]) { Write-Host "  [$($u[1])] OK" -ForegroundColor Green }
        else { Write-Host "  [$($u[1])] 无响应" -ForegroundColor Red; $fail++ }
    }

    Write-Hdr '③ 数据完整性'
    $daily = @(Get-ChildItem (Join-Path $Root 'data\kline_daily') -Directory -Filter 'date=*' -ErrorAction SilentlyContinue).Count
    $enriched = @(Get-ChildItem (Join-Path $Root 'data\kline_daily_enriched') -Directory -Filter 'date=*' -ErrorAction SilentlyContinue).Count
    Write-Host "  日K $daily 天 / enriched $enriched 天"
    if ($daily -lt 250) { Write-Warn '  日K < 250 天, 建议 tsp data 补齐'; $fail++ }
    if ($enriched -lt 250) { Write-Warn '  enriched < 250 天, 建议 tsp index 重建'; $fail++ }

    Write-Hdr '④ 系统资源'
    $os = Get-CimInstance Win32_OperatingSystem
    Write-Host ("  可用内存 {0:N1} GB / 总 {1:N1} GB" -f ($os.FreePhysicalMemory/1MB), ($os.TotalVisibleMemorySize/1MB))
    $disk = Get-PSDrive -Name ($Root.Substring(0,1)) -ErrorAction SilentlyContinue
    if ($disk) { Write-Host ("  磁盘剩余 {0:N1} GB" -f ($disk.Free/1GB)) }

    Write-Hdr '⑤ 守护计划任务'
    $tasks = Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object { $_.TaskName -like 'TSP-*' }
    if ($tasks) { $tasks | ForEach-Object { Write-Host ("  {0}  [{1}]" -f $_.TaskName, $_.State) } }
    else { Write-Warn '  无 TSP-* 计划任务 (tsp guard 注册)'; $fail++ }

    Write-Host ''
    if ($fail -eq 0) { Write-Ok '体检通过, 全链路健康。' }
    else { Write-Err "体检发现 $fail 项异常, 见上。可先 tsp start 恢复。" }
}

# ---------------------------------------------------------------------
# build — 重建前端
# ---------------------------------------------------------------------
function Invoke-Build {
    $fe = Join-Path $Root 'frontend'
    if (-not (Get-Command node -ErrorAction SilentlyContinue)) { Write-Err '需要 Node 20+ 才能重建前端'; exit 1 }
    Write-Hdr '重建前端 (tsc + vite)'
    Push-Location $fe
    & node (Join-Path $fe 'node_modules\typescript\bin\tsc') -b
    if ($LASTEXITCODE -ne 0) { Pop-Location; Write-Err 'tsc 构建失败'; exit 1 }
    & node (Join-Path $fe 'node_modules\vite\bin\vite.js') build
    $ec = $LASTEXITCODE
    Pop-Location
    if ($ec -ne 0) { Write-Err 'vite 构建失败'; exit 1 }
    Write-Ok '前端构建完成。后端已伺服新 dist (Ctrl+F5 强刷)。'
}

# ---------------------------------------------------------------------
# help / 默认 — 状态总览 + 帮助
# ---------------------------------------------------------------------
function Show-Help {
    Show-Status
    Write-Hdr '子命令'
    $lines = @(
        'start      一键启动 (装依赖/下快照/起双服务/自检/开浏览器)',
        'stop       停止全部服务',
        'clean      深度清理 (停止+移除计划任务+删 venv)',
        'restart    停止后重新一键启动',
        'status     端口/进程/数据新鲜度/管道调度',
        'backend    只启动后端 3018',
        'source     只启动数据源 3021',
        'data       检查 + 补日K缺口',
        'index      触发盘后管道重建 enriched 指标',
        'guard      注册/更新进程守护计划任务',
        'daily      每日清算编排 (补数据→管道→同步→财务→快照)',
        'snapshot   打包数据快照并上传腾讯云',
        'sync       数据 commit+push 到 GitHub',
        'financial  财务缺口检测+补录',
        'logs       看日志 (logs [backend|source|git|guard])',
        'doctor     全链路体检',
        'build      重建前端产物',
        'help       帮助'
    )
    $lines | ForEach-Object { Write-Host ("  " + $_) }
    Write-Host ''
}

# ---------------------------------------------------------------------
# 主分发
# ---------------------------------------------------------------------
switch -Regex ($Command) {
    '^start$'      { & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root 'quick-start.ps1') @Rest; exit $LASTEXITCODE }
    '^stop$'       { Stop-Services }
    '^clean$'      { Invoke-Clean }
    '^restart$'    { Stop-Services; & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root 'quick-start.ps1') @Rest; exit $LASTEXITCODE }
    '^status$'     { Show-Status }
    '^backend$'    { Invoke-Script (Join-Path $Scripts 'start-backend.ps1') }
    '^source$'     { Invoke-Script (Join-Path $Scripts 'start-aksource.ps1') }
    '^data$'       { Invoke-Script (Join-Path $Scripts 'fix-data.ps1') }
    '^index$'      { Invoke-Index }
    '^guard$'      { Invoke-Script (Join-Path $Scripts 'setup-keeper.ps1') }
    '^daily$'      { Invoke-Daily }
    '^snapshot$'   { Invoke-Snapshot }
    '^sync$'       { Invoke-Script (Join-Path $Scripts 'git-sync.ps1') }
    '^financial$'  { Invoke-Py (Join-Path $Scripts 'fix_financial.py') @('run') }
    '^logs$'       { Show-Logs ($Rest | Select-Object -First 1) }
    '^doctor$'     { Invoke-Doctor }
    '^build$'      { Invoke-Build }
    '^help$'       { Show-Help }
    default        { Show-Help }
}
