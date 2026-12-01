# TSP data sync to GitHub (idempotent, self-healing).
# Commits uncommitted data changes and pushes to origin/main.
# If push fails, commits stay local (ahead), next run retries automatically.
# Triggered by scheduled task TSP-git-sync at 16:45 / 17:45 / 19:00.
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$LogDir = Join-Path $Root "data\logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Force -Path $LogDir | Out-Null }
$Log = Join-Path $LogDir "git-sync.log"

$env:NO_PROXY = "ghfast.top,github.com"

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

# Push (retries automatically next run if this push fails)
git push origin main 2>$null | Out-Null
if ($LASTEXITCODE -eq 0) {
    Write-Log "push OK"
    exit 0
} else {
    Write-Log "push FAILED - will retry next run"
    exit 1
}
