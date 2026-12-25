<#
.SYNOPSIS
  Run scigent from this source checkout (Windows): DB server -> core -> native window.

.DESCRIPTION
  The boot itself is the desktop launcher (packaging\launcher, "dev mode"): it creates/starts a
  per-user PostgreSQL cluster, runs `alembic upgrade head`, then opens the native Qt window with the
  core running in-process (the only UI; `--ui none` runs a headless boot-and-exit smoke check instead).
  This script only prepares what the launcher needs:
    1. .venv with scigent[qt] installed (uv if present, else py/python -m venv + pip); re-installed
       when pyproject.toml changes. Hosts with no PySide6 wheel cannot run the desktop app (exit 1).
    2. a PostgreSQL 17 bin dir (pgvector must be installed for it; the launcher verifies)
    3. a Claude Code CLI fallback when the SDK wheel bundles none (e.g. Windows ARM64) and no
       claude.exe is on PATH

  Works on Windows PowerShell 5.1 and PowerShell 7. If scripts are blocked:
    powershell -ExecutionPolicy Bypass -File .\scigent.ps1

  Environment:
    SCIGENT_PG_BIN            PostgreSQL bin dir (default: pg_config, then C:\Program Files\PostgreSQL\<ver>\bin)
    SCIGENT_PYTHON            base interpreter for .venv (>= 3.12; default: py -3.12, py -3, python)
    SCIGENT_CLAUDE_CLI_PATH   claude.exe for the claude_code worker backend
    SCIGENT_SKIP_INSTALL=1    use .venv as is

.EXAMPLE
  .\scigent.ps1                 # boot and open the Scigent window
  .\scigent.ps1 --ui none       # headless smoke: boot the DB and core, then exit
  .\scigent.ps1 --dry-run       # print the boot plan; changes nothing
  .\scigent.ps1 --status        # is it running (pid)
  .\scigent.ps1 --stop          # shut a running instance down
  .\scigent.ps1 --help          # all launcher options
#>
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Venv = Join-Path $Root ".venv"
$Py = Join-Path $Venv "Scripts\python.exe"

function Note([string]$msg) { [Console]::Error.WriteLine("scigent: $msg") }
function Has([string]$name) { [bool](Get-Command $name -ErrorAction SilentlyContinue) }
function Invoke-Checked([string]$what, [scriptblock]$block) {
  & $block
  if ($LASTEXITCODE) { throw "$what failed (exit $LASTEXITCODE)" }
}

# ---- 1. Python environment ---------------------------------------------------------------
function Find-BasePython {
  $candidates = @()
  if ($env:SCIGENT_PYTHON) { $candidates += , @($env:SCIGENT_PYTHON) }
  $candidates += , @("py", "-3.12"); $candidates += , @("py", "-3.13"); $candidates += , @("py", "-3")
  $candidates += , @("python"); $candidates += , @("python3")
  foreach ($c in $candidates) {
    if (-not (Has $c[0])) { continue }
    $exeArgs = @($c | Select-Object -Skip 1)
    & $c[0] @exeArgs -c "import sys; sys.exit(sys.version_info < (3, 12))" 2>$null
    if ($LASTEXITCODE -eq 0) { return , $c }
  }
  return $null
}

if ($env:SCIGENT_SKIP_INSTALL -ne "1") {
  if (-not (Test-Path $Py)) {
    Note "creating .venv"
    if (Has "uv") {
      Invoke-Checked "uv venv" { uv venv --python 3.12 $Venv }
    } else {
      $base = Find-BasePython
      if (-not $base) { throw "Python >= 3.12 not found (set SCIGENT_PYTHON, or install uv: https://docs.astral.sh/uv/)" }
      $baseArgs = @($base | Select-Object -Skip 1)
      Invoke-Checked "python -m venv" { & $base[0] @baseArgs -m venv $Venv }
    }
  }
  $stamp = Join-Path $Venv ".scigent-install-stamp"
  $want = (Get-FileHash -Algorithm SHA256 (Join-Path $Root "pyproject.toml")).Hash.ToLower()
  $have = if (Test-Path $stamp) { (Get-Content $stamp -Raw).Trim() } else { "" }
  if ($have -ne $want) {
    Note "installing scigent into .venv (first run or pyproject.toml changed; torch/docling make this slow)"
    # The desktop window is the only UI and needs PySide6. Where no wheel exists for this
    # host/Python there is nothing to fall back to: stop (the CLI still works without the extra).
    if (Has "uv") {
      uv pip install --python $Py -e "$($Root)[qt]"
    } else {
      Invoke-Checked "pip upgrade" { & $Py -m pip install --upgrade pip }
      & $Py -m pip install -e "$($Root)[qt]"
    }
    if ($LASTEXITCODE) {
      Note "installing scigent[qt] failed (exit $LASTEXITCODE); see the output above. If PySide6 has no wheel for this host the desktop app cannot run here (CLI only: pip install -e .)"
      exit 1
    }
    Set-Content -Path $stamp -Value $want -NoNewline -Encoding ascii
  }
}
if (-not (Test-Path $Py)) { throw "no .venv at $Venv (unset SCIGENT_SKIP_INSTALL to create it)" }

# ---- 2. PostgreSQL -------------------------------------------------------------------------
function Test-PgBin([string]$dir) {
  return $dir -and (Test-Path (Join-Path $dir "pg_ctl.exe")) -and (Test-Path (Join-Path $dir "postgres.exe"))
}
$PgBin = $env:SCIGENT_PG_BIN
if (-not $PgBin -and (Has "pg_config")) {
  $cand = (& pg_config --bindir 2>$null)
  if ($cand -and (Test-PgBin $cand.Trim())) { $PgBin = $cand.Trim() }
}
if (-not $PgBin) {
  # Prefer major 17 (packaging\versions.env PG_MAJOR); then the newest installed.
  $roots = @("$env:ProgramFiles\PostgreSQL")
  $preferred = $roots | ForEach-Object { Join-Path $_ "17\bin" } | Where-Object { Test-PgBin $_ } | Select-Object -First 1
  if ($preferred) { $PgBin = $preferred }
  else {
    $PgBin = Get-ChildItem -Path $roots -Directory -ErrorAction SilentlyContinue |
      Sort-Object { [int]($_.Name -replace '\D.*$', '0') } -Descending |
      ForEach-Object { Join-Path $_.FullName "bin" } | Where-Object { Test-PgBin $_ } | Select-Object -First 1
  }
}
if (-not $PgBin) { Note "PostgreSQL (17 + pgvector) not found; set SCIGENT_PG_BIN. The launcher will report what is missing." }

# ---- 3. Claude Code CLI fallback --------------------------------------------------------------
# Only when nothing better exists: the SDK's bundled CLI or claude.exe on PATH win (the launcher and
# the SDK look there themselves). A VS Code extension's native binary is a last resort.
$bundled = Join-Path $Venv "Lib\site-packages\claude_agent_sdk\_bundled\claude.exe"
$onPath = Get-Command "claude.exe" -CommandType Application -ErrorAction SilentlyContinue
if (-not $env:SCIGENT_CLAUDE_CLI_PATH -and -not (Test-Path $bundled) -and -not $onPath) {
  $ext = Get-ChildItem -Path (Join-Path $env:USERPROFILE ".vscode\extensions") -Directory -Filter "anthropic.claude-code-*" -ErrorAction SilentlyContinue |
    Sort-Object Name -Descending |
    ForEach-Object { Join-Path $_.FullName "resources\native-binary\claude.exe" } |
    Where-Object { Test-Path $_ } | Select-Object -First 1
  if ($ext) {
    $env:SCIGENT_CLAUDE_CLI_PATH = $ext
    Note "using Claude Code CLI from VS Code: $ext"
  }
}

# ---- 4. Boot ----------------------------------------------------------------------------------
$launcherArgs = @((Join-Path $Root "packaging\launcher\launch.py"), "--python", $Py)
if ($PgBin) { $launcherArgs += @("--pg-bin", $PgBin) }
$launcherArgs += $args
& $Py @launcherArgs
exit $LASTEXITCODE
