<#
.SYNOPSIS
  Produce a PostgreSQL + pgvector prefix for Windows x64 at -Prefix.

.DESCRIPTION
  Server: EnterpriseDB's official "binaries" zip (the same build the postgresql.org Windows
  installer uses; PostgreSQL License, freely redistributable). We strip pgAdmin, StackBuilder,
  docs and debug symbols.
  pgvector: compiled from source against that server with MSVC (nmake /F Makefile.win, as
  documented by pgvector). Must run where cl.exe and nmake.exe are on PATH, i.e. a
  "x64 Native Tools Command Prompt" or after ilammy/msvc-dev-cmd in CI.

.EXAMPLE
  pwsh packaging/postgres/build_postgres_windows.ps1 -Prefix packaging/build/windows/pgsql
#>
param(
  [Parameter(Mandatory = $true)][string]$Prefix,
  [string]$Work = ""
)
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$v = @{}
Get-Content (Join-Path $here "..\versions.env") | ForEach-Object {
  if ($_ -match '^\s*([A-Z0-9_]+)=(.*)$') { $v[$Matches[1]] = $Matches[2].Trim() }
}
if (-not $Work) { $Work = "$Prefix.work" }
New-Item -ItemType Directory -Force -Path $Work | Out-Null
$Work = (Resolve-Path $Work).Path

foreach ($tool in "cl", "nmake") {
  if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
    throw "$tool not on PATH: run from an 'x64 Native Tools Command Prompt for VS' (or ilammy/msvc-dev-cmd in CI)"
  }
}

# ---- PostgreSQL (EDB binaries) ----------------------------------------------------------------
$zipName = "postgresql-$($v.PG_VERSION)-$($v.EDB_BUILD)-windows-x64-binaries.zip"
$zip = Join-Path $Work $zipName
if (-not (Test-Path $zip)) {
  Invoke-WebRequest -Uri "https://get.enterprisedb.com/postgresql/$zipName" -OutFile $zip
}
Write-Host "EDB zip sha256: $((Get-FileHash $zip -Algorithm SHA256).Hash)"
$extract = Join-Path $Work "edb"
if (Test-Path $extract) { Remove-Item -Recurse -Force $extract }
& tar.exe -xf $zip -C (New-Item -ItemType Directory -Force -Path $extract).FullName
if ($LASTEXITCODE -ne 0) { throw "failed to extract $zip" }
if (Test-Path $Prefix) { Remove-Item -Recurse -Force $Prefix }
Move-Item (Join-Path $extract "pgsql") $Prefix
$Prefix = (Resolve-Path $Prefix).Path
foreach ($junk in "pgAdmin 4", "StackBuilder", "doc", "symbols") {
  $p = Join-Path $Prefix $junk
  if (Test-Path $p) { Remove-Item -Recurse -Force $p }
}

# ---- pgvector ---------------------------------------------------------------------------------
$pgvTar = Join-Path $Work "pgvector-$($v.PGVECTOR_VERSION).tar.gz"
if (-not (Test-Path $pgvTar)) {
  Invoke-WebRequest -Uri "https://github.com/pgvector/pgvector/archive/refs/tags/v$($v.PGVECTOR_VERSION).tar.gz" -OutFile $pgvTar
}
Write-Host "pgvector tarball sha256: $((Get-FileHash $pgvTar -Algorithm SHA256).Hash)"
& tar.exe -xzf $pgvTar -C $Work
$pgvSrc = Join-Path $Work "pgvector-$($v.PGVECTOR_VERSION)"
$env:PGROOT = $Prefix
Push-Location $pgvSrc
try {
  & nmake /NOLOGO /F Makefile.win
  if ($LASTEXITCODE -ne 0) { throw "pgvector build failed" }
  & nmake /NOLOGO /F Makefile.win install
  if ($LASTEXITCODE -ne 0) { throw "pgvector install failed" }
} finally { Pop-Location }

# ---- MSVC runtime -----------------------------------------------------------------------------
# EDB's server binaries link the VC++ 2015-2022 runtime; ship it app-locally (Microsoft permits
# redistributing these DLLs) instead of requiring the user to install vc_redist.
$bin = Join-Path $Prefix "bin"
foreach ($dll in "vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll") {
  if (-not (Test-Path (Join-Path $bin $dll))) {
    $sys = Join-Path $env:WINDIR "System32\$dll"
    if (Test-Path $sys) { Copy-Item $sys $bin }
  }
}

# ---- self-test from a relocated copy ------------------------------------------------------------
$t = Join-Path ([System.IO.Path]::GetTempPath()) ("pgself-" + [guid]::NewGuid())
Copy-Item -Recurse $Prefix (Join-Path $t "pgsql")
$b = Join-Path $t "pgsql\bin"
$data = Join-Path $t "data"
& "$b\initdb.exe" -D $data -U postgres --auth=trust --encoding=UTF8 --no-locale --no-instructions | Out-Null
if ($LASTEXITCODE -ne 0) { throw "selftest initdb failed" }
& "$b\pg_ctl.exe" -D $data -l (Join-Path $t "pg.log") -w -o "-c port=55499 -c listen_addresses=127.0.0.1" start
if ($LASTEXITCODE -ne 0) { Get-Content (Join-Path $t "pg.log"); throw "selftest start failed" }
try {
  "CREATE EXTENSION vector; SELECT extversion FROM pg_extension WHERE extname='vector'; SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector;" |
    & "$b\psql.exe" -h 127.0.0.1 -p 55499 -U postgres -d postgres -v ON_ERROR_STOP=1 -qAt
  if ($LASTEXITCODE -ne 0) { throw "selftest pgvector query failed" }
} finally {
  & "$b\pg_ctl.exe" -D $data -m fast -w stop | Out-Null
  Remove-Item -Recurse -Force $t -ErrorAction SilentlyContinue
}
Write-Host "PostgreSQL $($v.PG_VERSION) + pgvector $($v.PGVECTOR_VERSION) ready at $Prefix (selftest ok)"
