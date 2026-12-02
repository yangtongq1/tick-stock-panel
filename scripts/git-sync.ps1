# TSP data sync to GitHub (idempotent, self-healing).
# Commits uncommitted data changes and pushes to origin/main.
# Proxy is auto-detected: env var -> Windows system proxy -> common local ports.
# Push prefers direct github.com via proxy (ghfast mirror drops large uploads).
# If push fails, commits stay local (ahead), next run retries automatically.
# Triggered by scheduled task TSP-git-sync at 16:45 / 17:45 / 19:00.
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$LogDir = Join-Path $Root "data\logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Force -Path $LogDir | Out-Null }
$Log = Join-Path $LogDir "git-sync.log"

function Write-Log($msg) {
    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$stamp] $msg"
    Add-Content -Path $Log -Value $line -Encoding UTF8
    Write-Host $line
}

function Resolve-Proxy {
    # 1. Environment variables (process-level)
    foreach ($name in @("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")) {
        $v = [Environment]::GetEnvironmentVariable($name)
        if ($v -and $v -match "^https?://") { return $v }
    }
    # 2. Windows system proxy (registry)
    try {
        $reg = Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings" -ErrorAction Stop
        if ($reg.ProxyEnable -eq 1 -and $reg.ProxyServer) {
            $ps = [string]$reg.ProxyServer
            if ($ps -match "https?=([^;]+)") { $ps = $Matches[1] }
            $ps = $ps -replace "^https?://", ""
            if ($ps -notmatch ":") { $ps = "$ps`:80" }
            return "http://$ps"
        }
    } catch {}
    # 3. Scan common local proxy ports
    foreach ($port in @(7897, 7890, 10809, 10808, 51993, 8889, 2080)) {
        try {
            $c = New-Object System.Net.Sockets.TcpClient
            $r = $c.BeginConnect("127.0.0.1", $port, $null, $null)
            if ($r.AsyncWaitHandle.WaitOne(400)) { $c.Close(); return "http://127.0.0.1:$port" }
            $c.Close()
        } catch {}
    }
    return $null
}

try {
    Set-Location $Root
} catch {
    Write-Log "chdir failed: $($_.Exception.Message)"
    exit 1
}

# Stage all changes
git add -A 2>$null

# Commit if anything is staged
$staged = @(git diff --cached --name-only 2>$null)
if ($staged.Count -eq 0) {
    Write-Log "no changes to commit"
} else {
    $d = Get-Date -Format "yyyy-MM-dd"
    git commit -m "data: pipeline sync $d" 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Log "commit failed"
    } else {
        Write-Log "committed $($staged.Count) files"
    }
}

# Get github.com credentials (non-interactive, from credential manager cache)
$credOut = "protocol=https`nhost=github.com`n`n" | git credential fill 2>$null
$user = ($credOut | Where-Object { $_ -like "username=*" } | Select-Object -First 1) -replace "username=", ""
$pass = ($credOut | Where-Object { $_ -like "password=*" } | Select-Object -First 1) -replace "password=", ""

$Proxy = Resolve-Proxy
if ($Proxy) { Write-Log "proxy detected: $Proxy" } else { Write-Log "no proxy detected" }

$ok = $false

# Channel 1: ghfast direct (reliable for small pushes)
for ($i = 1; $i -le 3; $i++) {
    $env:NO_PROXY = "ghfast.top,github.com"
    Remove-Item Env:HTTPS_PROXY -ErrorAction SilentlyContinue
    Remove-Item Env:HTTP_PROXY -ErrorAction SilentlyContinue
    Remove-Item Env:https_proxy -ErrorAction SilentlyContinue
    Remove-Item Env:http_proxy -ErrorAction SilentlyContinue
    git push origin main 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { Write-Log "push OK via ghfast (attempt $i)"; $ok = $true; break }
    Start-Sleep -Seconds 3
}

# Channel 2: github.com direct via proxy + credential (fallback for large pushes)
if (-not $ok -and $Proxy -and $user -and $pass) {
    git config --global --unset url."https://ghfast.top/https://github.com/".insteadOf 2>$null
    $env:HTTPS_PROXY = $Proxy
    $env:HTTP_PROXY = $Proxy
    $env:NO_PROXY = ""
    $pushUrl = "https://${user}:${pass}@github.com/yangtongq1/tick-stock-panel.git"
    for ($i = 1; $i -le 3; $i++) {
        git push $pushUrl main 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { Write-Log "push OK via proxy (attempt $i)"; $ok = $true; break }
        Start-Sleep -Seconds 3
    }
    git config --global url."https://ghfast.top/https://github.com/".insteadOf "https://github.com/" 2>$null
}

if ($ok) {
    exit 0
} else {
    Write-Log "push FAILED after retries - will retry next run"
    exit 1
}
