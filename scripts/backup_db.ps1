param([switch]$DryRun, [string]$Tag = '')

# WAL-consistent SQLite backups, scheduled daily or run manually.
# ASCII-only for Windows PowerShell 5.1.
$ErrorActionPreference = 'Stop'
$KeepDays = 14
$proj = Split-Path -Parent $PSScriptRoot   # Project root is the parent of scripts/.
$src  = Join-Path $proj 'data\db.sqlite'
$dir  = Join-Path $proj 'data\backups'
$py   = Join-Path $proj '.venv\Scripts\python.exe'

if ($Tag -and $Tag -cnotmatch '^[A-Za-z0-9_-]+$') { Write-Error 'Invalid backup tag'; exit 1 }
if (-not (Test-Path $py)) { Write-Error "venv python not found: $py"; exit 1 }

$rotationArgs = @('-I', (Join-Path $PSScriptRoot 'backup_rotation.py'), '--dir', $dir, '--keep-days', $KeepDays)
if ($DryRun) {
    $rotationArgs += '--dry-run'
} else {
    if (-not (Test-Path $src)) { Write-Error "DB not found: $src"; exit 1 }
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $ts = Get-Date -Format 'yyyyMMdd-HHmmss'
    if ($Tag) { $name = "db.sqlite.$ts.$Tag" } else { $name = "db.sqlite.daily.$ts" }
    $dst = Join-Path $dir $name

    # Consistent snapshot including WAL contents via SQLite's online backup API.
    & $py -I -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$src" "$dst"
    if ($LASTEXITCODE -ne 0) { Write-Error "sqlite backup failed (exit $LASTEXITCODE)"; exit 1 }
    $rotationArgs += @('--protect', $name)
}

# Rotation must never fail a backup that already succeeded: no Stop on native stderr, catch launch errors.
$ErrorActionPreference = 'Continue'
try {
    & $py @rotationArgs
    if ($LASTEXITCODE -ne 0) { Write-Warning "backup rotation failed (exit $LASTEXITCODE)" }
} catch {
    Write-Warning ("backup rotation failed: " + $_)
}

if (-not $DryRun) {
    $mb = [math]::Round((Get-Item $dst).Length / 1MB, 1)
    Write-Output ("backup ok (WAL-consistent): " + $dst + " (" + $mb + " MB)")
}
exit 0
