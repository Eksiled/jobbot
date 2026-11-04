# Auto-backup of jobbot DB: consistent copy of data/db.sqlite into data/backups/ with rotation.
# Called by scheduled task "Jobbot DB Backup" (daily) or run manually.
# The DB is outside git - the only non-recoverable asset; this guards against corruption/mistakes.
# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI, Cyrillic comments break the parser.
# Uses the SQLite backup API (via venv python), NOT a raw file copy: the DB runs in WAL mode, so a
# plain copy of db.sqlite would miss committed changes still sitting in db.sqlite-wal (inconsistent backup).
$ErrorActionPreference = 'Stop'
$proj = Split-Path -Parent $PSScriptRoot   # корень проекта = родитель каталога scripts/ (портабельно, без хардкода пути)
$src  = Join-Path $proj 'data\db.sqlite'
$dir  = Join-Path $proj 'data\backups'
$py   = Join-Path $proj '.venv\Scripts\python.exe'

if (-not (Test-Path $src)) { Write-Error "DB not found: $src"; exit 1 }
if (-not (Test-Path $py))  { Write-Error "venv python not found: $py"; exit 1 }
New-Item -ItemType Directory -Force -Path $dir | Out-Null

$ts  = Get-Date -Format 'yyyyMMdd-HHmmss'
$dst = Join-Path $dir "db.sqlite.$ts"

# Consistent snapshot including WAL contents via SQLite's online backup API.
& $py -I -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$src" "$dst"
if ($LASTEXITCODE -ne 0) { Write-Error "sqlite backup failed (exit $LASTEXITCODE)"; exit 1 }

# Rotation: keep the 14 most recent DB backups. Only db.sqlite.* is touched -
# rescreen logs (rescreen_deleted_*.json) and anything else are left alone.
$keep = 14
Get-ChildItem -Path $dir -Filter 'db.sqlite.*' -File |
    Sort-Object LastWriteTime -Descending |
    Select-Object -Skip $keep |
    Remove-Item -Force -ErrorAction SilentlyContinue

$mb = [math]::Round((Get-Item $dst).Length / 1MB, 1)
Write-Output ("backup ok (WAL-consistent): " + $dst + " (" + $mb + " MB)")
