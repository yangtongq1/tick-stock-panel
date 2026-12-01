# TSP data sync to GitHub (idempotent, self-healing).
# Commits uncommitted data changes and pushes to origin/main.
# Push strategy: direct github.com via local proxy (ghfast mirror drops large uploads).
# If push fails, commits stay local (ahead), next run retries automatically.
# Triggered by scheduled task TSP-git-sync at 16:45 / 17:45 / 19:00.
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$LogDir = Join-Path $Root "data\logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Force -Path $LogDir | Out-Null }
$Log = Join-Path $LogDir "git-sync.log"

# Local proxy for github.com access. Change here if the proxy port changes.
$Proxy = "http://127.0.0.1:51993"

function Write-Log($msg) {
    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$stamp] $msg"
    Add-Content -Path $Log -Value $line -Encoding UTF8
    Write-Host $line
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

# Get github.com credentials from credential manager
$credOut = "protocol=https`nhost=github.com`n`n" | git credential fill 2>$null
$user = ($credOut | Where-Object { $_ -like "username=*" } | Select-Object -First 1) -replace "username=", ""
$pass = ($credOut | Where-Object { $_ -like "password=*" } | Select-Object -First 1) -replace "password=", ""
if (-not $user -or -not $pass) {
    Write-Log "credential not found, skip push (will retry next run)"
    exit 1
}
$pushUrl = "https://${user}:${pass}@github.com/yangtongq1/tick-stock-panel.git"

# Temporarily disable ghfast rewrite so github.com is pushed directly
git config --global --unset url."https://ghfast.top/https://github.com/".insteadOf 2>$null

$env:HTTPS_PROXY = $Proxy
$env:HTTP_PROXY = $Proxy
$env:NO_PROXY = ""

# Push with retries
$ok = $false
for ($i = 1; $i -le 6; $i++) {
    git push $pushUrl main 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        Write-Log "push OK (attempt $i)"
        $ok = $true
        break
    }
    Start-Sleep -Seconds 5
}

# Restore ghfast rewrite
git config --global url."https://ghfast.top/https://github.com/".insteadOf "https://github.com/" 2>$null

if ($ok) {
    exit 0
} else {
    Write-Log "push FAILED after retries - will retry next run"
    exit 1
}
