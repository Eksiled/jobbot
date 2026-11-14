param([switch]$DryRun, [string]$Tag = '')

# WAL-consistent SQLite backups, scheduled daily or run manually.
# ASCII-only for Windows PowerShell 5.1.
$ErrorActionPreference = 'Stop'
$KeepDays = 14
$proj = Split-Path -Parent $PSScriptRoot   # Project root is the parent of scripts/.
$src  = Join-Path $proj 'data\db.sqlite'
$dir  = Join-Path $proj 'data\backups'
$py   = Join-Path $proj '.venv\Scripts\python.exe'

function Write-BackupLog([string]$Level, [string]$Message) {
    try {
        New-Item -ItemType Directory -Force -Path $dir -ErrorAction Stop | Out-Null
        $messageLine = $Message -replace '[\r\n]+', ' ' -replace '[^\x20-\x7e]', '?'
        $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + " $Level $messageLine"
        Add-Content -LiteralPath (Join-Path $dir 'backup.log') -Value $line -Encoding ASCII -ErrorAction Stop
    } catch { }
}

if ($Tag -and $Tag -cnotmatch '^[A-Za-z0-9_-]+$') { Write-BackupLog 'ERROR' 'Invalid backup tag'; Write-Error 'Invalid backup tag'; exit 1 }
if (-not (Test-Path $py)) { Write-BackupLog 'ERROR' "venv python not found: $py"; Write-Error "venv python not found: $py"; exit 1 }

$rotationArgs = @('-I', (Join-Path $PSScriptRoot 'backup_rotation.py'), '--dir', $dir, '--keep-days', $KeepDays)
if ($DryRun) {
    $rotationArgs += '--dry-run'
} else {
    if (-not (Test-Path $src)) { Write-BackupLog 'ERROR' "DB not found: $src"; Write-Error "DB not found: $src"; exit 1 }
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $ts = Get-Date -Format 'yyyyMMdd-HHmmss'
    if ($Tag) { $name = "db.sqlite.$ts.$Tag" } else { $name = "db.sqlite.daily.$ts" }
    $dst = Join-Path $dir $name

    # Consistent snapshot including WAL contents via SQLite's online backup API.
    $backupFailure = $null
    try {
        $ErrorActionPreference = 'Continue'
        try {
            $backupOutput = @(& $py -I -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$src" "$dst" 2>&1)
            $backupExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = 'Stop'
        }
        $backupOutput | ForEach-Object { if ($_ -is [System.Management.Automation.ErrorRecord]) { Write-Output $_.ToString() } else { Write-Output $_ } }
        if ($backupExit -ne 0) { $backupFailure = "exit $backupExit; " + (($backupOutput | ForEach-Object { $_.ToString() }) -join ' ') }
    } catch {
        $backupFailure = $_.ToString()
    }
    if ($null -ne $backupFailure) {
        foreach ($path in @($dst, "$dst-journal", "$dst-wal", "$dst-shm")) {
            try { Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue } catch { }
        }
        Write-BackupLog 'ERROR' "backup failed: $backupFailure"
        Write-Error "sqlite backup failed: $backupFailure" -ErrorAction Continue
        exit 1
    }
    $rotationArgs += @('--protect', $name)
}

# Rotation must never fail a backup that already succeeded: no Stop on native stderr, catch launch errors.
$ErrorActionPreference = 'Continue'
try {
    $rotationOutput = @(& $py @rotationArgs 2>&1)
    $rotationExit = $LASTEXITCODE
    $rotationOutput | ForEach-Object { if ($_ -is [System.Management.Automation.ErrorRecord]) { Write-Output $_.ToString() } else { Write-Output $_ } }
    if ($rotationExit -ne 0) {
        $details = "exit $rotationExit; " + (($rotationOutput | ForEach-Object { $_.ToString() }) -join ' ')
        Write-BackupLog 'ERROR' "rotation failed: $details"
        Write-Warning "backup rotation failed (exit $rotationExit)"
    }
} catch {
    Write-BackupLog 'ERROR' ("rotation failed: " + $_.ToString())
    Write-Warning ("backup rotation failed: " + $_)
}

if (-not $DryRun) {
    $mb = [math]::Round((Get-Item $dst).Length / 1MB, 1)
    Write-Output ("backup ok (WAL-consistent): " + $dst + " (" + $mb + " MB)")
}
exit 0
