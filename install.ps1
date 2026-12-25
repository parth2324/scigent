<#
.SYNOPSIS
  Install scigent from this source checkout (Windows): Python environment + PostgreSQL.

.DESCRIPTION
    1. .venv with scigent[qt] installed (uv if present, else py/python -m venv + pip); re-installed
       when pyproject.toml changes. Hosts with no PySide6 wheel cannot run the desktop app (exit 1).
    2. PostgreSQL PG_VERSION + pgvector PGVECTOR_VERSION (packaging\versions.env) into .pgsql\: EDB's
       official PostgreSQL binaries, and pgvector compiled with MSVC (conda-forge, which the Linux / macOS
       installer uses, has no pgvector for PostgreSQL 17 on Windows). Needs the Visual Studio 2022 C++
       build tools; when they are missing it offers to install them with winget (one time, ~2-3 GB,
       administrator approval; -Yes skips the question). Re-installed when those versions change; a
       throwaway cluster proves that CREATE EXTENSION vector works. No Docker. Skipped when
       SCIGENT_PG_BIN names your own PostgreSQL.
  Idempotent: a re-run only redoes what changed. scigent.ps1 runs it (-Quiet) before every boot; the
  database cluster itself is created on first boot, under your user data directory.

  Works on Windows PowerShell 5.1 and PowerShell 7. If scripts are blocked:
    powershell -ExecutionPolicy Bypass -File .\install.ps1

  Environment:
    SCIGENT_PYTHON   base interpreter for .venv (>= 3.12; default: py -3.12, py -3, python)
    SCIGENT_PG_BIN   use this PostgreSQL bin dir (17 + pgvector) instead of installing one

.EXAMPLE
  .\install.ps1
.EXAMPLE
  .\install.ps1 -Yes      # unattended: install the C++ build tools without asking if they are missing
#>
param([switch]$Quiet, [switch]$Yes)
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Venv = Join-Path $Root ".venv"
$Py = Join-Path $Venv "Scripts\python.exe"
$PgSql = Join-Path $Root ".pgsql"
$Tools = Join-Path $Root ".pgsql-tools"

function Note([string]$msg) { [Console]::Error.WriteLine("install: $msg") }
function Has([string]$name) { [bool](Get-Command $name -ErrorAction SilentlyContinue) }
function Invoke-Checked([string]$what, [scriptblock]$block) {
  & $block
  if ($LASTEXITCODE) { throw "$what failed (exit $LASTEXITCODE)" }
}

$v = @{}
Get-Content (Join-Path $Root "packaging\versions.env") | ForEach-Object {
  if ($_ -match '^\s*([A-Z0-9_]+)=(.*)$') { $v[$Matches[1]] = $Matches[2].Trim() }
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

if (-not (Test-Path $Py)) {
  Note "creating .venv"
  if (Has "uv") {
    Invoke-Checked "uv venv" { uv venv --python $v.PYTHON_VERSION $Venv }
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

# ---- 2. PostgreSQL + pgvector ------------------------------------------------------------------
# conda-forge has no pgvector for PostgreSQL 17 on Windows, so this is the desktop bundle's recipe
# (packaging\postgres\build_postgres_windows.ps1): EDB's official PostgreSQL binaries zip, pgvector
# compiled from source with MSVC, then a self-test from a relocated copy.
function Find-VcVars {
  $vswhere = Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"
  if (-not (Test-Path $vswhere)) { return $null }
  $inst = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
  if (-not $inst) { return $null }
  $bat = Join-Path $inst "VC\Auxiliary\Build\vcvars64.bat"
  if (Test-Path $bat) { return $bat }
  return $null
}

$pgWant = "postgresql=$($v.PG_VERSION)-$($v.EDB_BUILD) pgvector=$($v.PGVECTOR_VERSION)"
$pgStamp = Join-Path $PgSql ".scigent-pg-stamp"
$pgOwnBin = Join-Path $PgSql "bin"
$pgHave = if (Test-Path $pgStamp) { (Get-Content $pgStamp -Raw).Trim() } else { "" }
if ($env:SCIGENT_PG_BIN) {
  if (-not (Test-Path (Join-Path $env:SCIGENT_PG_BIN "pg_ctl.exe"))) { throw "SCIGENT_PG_BIN=$($env:SCIGENT_PG_BIN) has no pg_ctl.exe" }
  $PgBin = $env:SCIGENT_PG_BIN
} elseif ($pgHave -eq $pgWant -and (Test-Path (Join-Path $pgOwnBin "pg_ctl.exe"))) {
  $PgBin = $pgOwnBin
} else {
  $arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
  if ($arch -ne "X64") {
    throw "no PostgreSQL build for Windows $arch; install PostgreSQL $($v.PG_MAJOR) + pgvector yourself and set SCIGENT_PG_BIN"
  }
  if (-not ((Has "cl") -and (Has "nmake"))) {
    $vcvars = Find-VcVars
    if (-not $vcvars) {
      if (-not (Has "winget")) {
        throw "pgvector is compiled on Windows and needs the Visual Studio C++ build tools: install 'Visual Studio 2022 Build Tools' with the 'Desktop development with C++' workload, then re-run (or set SCIGENT_PG_BIN)"
      }
      Note "pgvector is compiled on Windows: it needs Visual Studio 2022 Build Tools (C++ workload, ~2-3 GB, one time; Windows asks for administrator approval)"
      $ok = $Yes
      if (-not $ok) {
        try { $ok = (Read-Host "install: install them now with winget? [y/N]") -match '^(y|yes)$' } catch { $ok = $false }
      }
      if (-not $ok) { throw "Visual Studio Build Tools not installed; re-run with -Yes to install them, install them yourself, or set SCIGENT_PG_BIN" }
      & winget install --id Microsoft.VisualStudio.2022.BuildTools --exact --accept-package-agreements --accept-source-agreements `
        --override "--quiet --wait --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
      $vcvars = Find-VcVars
      if (-not $vcvars) { throw "Visual Studio Build Tools installation did not finish (winget exit $LASTEXITCODE); see above" }
    }
    # The x64 Native Tools environment (cl, nmake, INCLUDE, LIB) into this process.
    & cmd.exe /d /c "`"$vcvars`" >nul 2>&1 && set" | ForEach-Object {
      if ($_ -match '^([^=]+)=(.*)$') { Set-Item -Path "env:$($Matches[1])" -Value $Matches[2] }
    }
    if (-not (Has "cl")) { throw "loading $vcvars did not put cl.exe on PATH" }
  }
  Note "installing PostgreSQL $($v.PG_VERSION) (EDB) + pgvector $($v.PGVECTOR_VERSION) (built with MSVC) into .pgsql"
  # binaries only: the database cluster lives in your user data directory
  try {
    & (Join-Path $Root "packaging\postgres\build_postgres_windows.ps1") -Prefix $PgSql -Work (Join-Path $Tools "work")
  } catch {
    if (Test-Path $PgSql) { Remove-Item -Recurse -Force $PgSql }
    throw "installing PostgreSQL failed: $_"
  }
  Set-Content -Path $pgStamp -Value $pgWant -NoNewline -Encoding ascii
  $PgBin = $pgOwnBin
}

if (-not $Quiet) {
  Note "ready: .venv ($(& $Py -c 'import sys; print(sys.version.split()[0])')), PostgreSQL bin $PgBin"
  Note "start scigent with .\scigent.ps1 (first boot creates the database and asks for credentials)"
}
