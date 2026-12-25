<#
.SYNOPSIS
  Build the Windows x64 artifacts:
    packaging\build\windows\Scigent-<version>-windows-x64.zip       (portable; run Scigent.exe)
    packaging\build\windows\Scigent-<version>-windows-x64-setup.exe (Inno Setup, per-user, no admin)

.DESCRIPTION
  Run from an "x64 Native Tools Command Prompt for VS" PowerShell (pgvector and the Scigent.exe
  stub are compiled with MSVC) with uv, Python >= 3.11 and Inno Setup 6 (iscc.exe) available.
  Without cl.exe the stub falls back to clang or MinGW gcc (+ windres) when they are on PATH.

  Entry points in the bundle:
    Scigent.exe   GUI-subsystem stub (scigent_stub.c): runs python\pythonw.exe -s -E launcher\launch.py,
                  no console; the default UI is the native Qt window. Icon + version resource.
    Scigent.cmd   console entry for troubleshooting (logs on the console; Ctrl-C stops cleanly).

.EXAMPLE
  pwsh packaging/windows/build_windows.ps1 [-PgPrefix DIR] [-Extras document] [-NoInstaller]
#>
param(
  [string]$PgPrefix = "",
  [string]$Extras = "",
  [switch]$NoInstaller
)
$ErrorActionPreference = "Stop"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$pkg = (Resolve-Path (Join-Path $here "..")).Path
$repo = (Resolve-Path (Join-Path $pkg "..")).Path
$v = @{}
Get-Content (Join-Path $pkg "versions.env") | ForEach-Object {
  if ($_ -match '^\s*([A-Z0-9_]+)=(.*)$') { $v[$Matches[1]] = $Matches[2].Trim() }
}
$out = Join-Path $pkg "build\windows"
$bundle = Join-Path $out "Scigent"
New-Item -ItemType Directory -Force -Path $out | Out-Null
$version = (& python -c "import tomllib,sys;print(tomllib.load(open(sys.argv[1],'rb'))['project']['version'])" (Join-Path $repo "pyproject.toml")).Trim()

if (-not $PgPrefix) {
  $PgPrefix = Join-Path $out "pgsql-$($v.PG_VERSION)-pgvector-$($v.PGVECTOR_VERSION)"
  if (-not (Test-Path (Join-Path $PgPrefix "bin\postgres.exe"))) {
    & (Join-Path $pkg "postgres\build_postgres_windows.ps1") -Prefix $PgPrefix -Work (Join-Path $out "pg-work")
  }
}

if (Test-Path $bundle) { Remove-Item -Recurse -Force $bundle }
$bundleArgs = @((Join-Path $pkg "build_bundle.py"), "--out", $bundle, "--work", (Join-Path $out "work"), "--pg-prefix", $PgPrefix)
if ($Extras) { $bundleArgs += @("--extras", $Extras) }
& python @bundleArgs
if ($LASTEXITCODE) { throw "build_bundle.py failed" }

Copy-Item (Join-Path $here "Scigent.cmd") $bundle
Copy-Item (Join-Path $bundle "icons\svg\scigent-tile.svg") (Join-Path $bundle "scigent.svg")  # scalable brand tile
Copy-Item (Join-Path $bundle "icons\scigent.ico") $bundle  # shortcuts + uninstall entry

# ---- Scigent.exe (GUI-subsystem stub; see scigent_stub.c for why not plain pythonw.exe shortcuts)
$stubWork = Join-Path $out "stub"
if (Test-Path $stubWork) { Remove-Item -Recurse -Force $stubWork }
New-Item -ItemType Directory -Force -Path $stubWork | Out-Null
Copy-Item (Join-Path $here "scigent.rc") $stubWork
Copy-Item (Join-Path $bundle "icons\scigent.ico") $stubWork
$verParts = @(($version -split '[^0-9]+' | Where-Object { $_ -ne "" } | Select-Object -First 3) + @("0", "0", "0", "0")) | Select-Object -First 4
$verComma = ($verParts -join ",")
Set-Content -Path (Join-Path $stubWork "version.h") -Encoding ascii -Value @(
  "#define SCIGENT_VERSION_COMMA $verComma",
  "#define SCIGENT_VERSION_STR `"$version`""
)
$stubSrc = Join-Path $here "scigent_stub.c"
$stubExe = Join-Path $bundle "Scigent.exe"
Push-Location $stubWork
try {
  if (Get-Command cl.exe -ErrorAction SilentlyContinue) {
    & rc.exe /nologo /fo scigent.res scigent.rc
    if ($LASTEXITCODE) { throw "rc.exe failed" }
    & cl.exe /nologo /O2 /W3 /DUNICODE /D_UNICODE $stubSrc scigent.res "/Fe:$stubExe" /link /SUBSYSTEM:WINDOWS shell32.lib user32.lib
    if ($LASTEXITCODE) { throw "cl.exe failed (Scigent.exe stub)" }
  } elseif ((Get-Command windres -ErrorAction SilentlyContinue) -and ((Get-Command clang -ErrorAction SilentlyContinue) -or (Get-Command gcc -ErrorAction SilentlyContinue))) {
    $cc = if (Get-Command clang -ErrorAction SilentlyContinue) { "clang" } else { "gcc" }
    & windres scigent.rc -O coff -o scigent.res
    if ($LASTEXITCODE) { throw "windres failed" }
    & $cc -O2 -municode -mwindows -o $stubExe $stubSrc scigent.res -lshell32 -luser32
    if ($LASTEXITCODE) { throw "$cc failed (Scigent.exe stub)" }
  } else {
    throw "no C compiler for the Scigent.exe stub: run from an x64 Native Tools prompt (cl.exe), or put clang/gcc + windres on PATH"
  }
} finally { Pop-Location }
Write-Host "built $stubExe"

# Portable zip. tar.exe (bsdtar, built into Windows 10+) handles >2 GB, unlike Compress-Archive on PS 5.1.
$zip = Join-Path $out "Scigent-$version-windows-x64.zip"
if (Test-Path $zip) { Remove-Item -Force $zip }
& tar.exe -a -c -f $zip -C $out "Scigent"
if ($LASTEXITCODE) { throw "zip failed" }
Write-Host "built $zip"

if (-not $NoInstaller) {
  $iscc = (Get-Command iscc.exe -ErrorAction SilentlyContinue).Source
  if (-not $iscc) { $iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" }
  if (-not (Test-Path $iscc)) { throw "Inno Setup 6 (ISCC.exe) not found; install it or pass -NoInstaller" }
  & $iscc "/DAppVersion=$version" "/DSourceDir=$bundle" "/DOutputDir=$out" (Join-Path $here "scigent.iss")
  if ($LASTEXITCODE) { throw "ISCC failed" }
  Write-Host "built $(Join-Path $out "Scigent-$version-windows-x64-setup.exe")"
}
