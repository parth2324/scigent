; Inno Setup 6 script. Built by build_windows.ps1:
;   iscc /DAppVersion=0.2.0 /DSourceDir=<bundle dir> /DOutputDir=<out> scigent.iss
; Per-user install (no admin, no UAC): PostgreSQL refuses to run with an elevated token, and a
; per-user install also means "launch after install" never inherits elevation.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #error SourceDir must be defined (/DSourceDir=...)
#endif
#ifndef OutputDir
  #define OutputDir "."
#endif

[Setup]
AppId={{6F1C2B9E-5C2D-4C5B-9D61-2B0C7C1E5A10}
AppName=Scigent
AppVersion={#AppVersion}
AppPublisher=Scigent
DefaultDirName={localappdata}\Programs\Scigent
DefaultGroupName=Scigent
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=Scigent-{#AppVersion}-windows-x64-setup
Compression=lzma2/max
SolidCompression=yes
LZMANumBlockThreads=4
WizardStyle=modern
UninstallDisplayName=Scigent
UninstallDisplayIcon={app}\Scigent.exe
SetupIconFile={#SourceDir}\scigent.ico
; The bundle exceeds 2 GB uncompressed; Inno handles it, but keep one setup.exe (no disk spanning).
DiskSpanning=no

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
; Scigent.exe is a GUI-subsystem stub (scigent_stub.c) that runs python\pythonw.exe -s -E launcher\launch.py:
; no console, the native Qt window (the only UI). The AppUserModelID must
; equal the one the process sets (scigent_launcher.qt_shell / scigent.platforms.qt.app) so the
; window, a pinned taskbar icon and toast notifications all group as "Scigent".
Name: "{group}\Scigent"; Filename: "{app}\Scigent.exe"; WorkingDir: "{app}"; IconFilename: "{app}\scigent.ico"; AppUserModelID: "Scigent.Desktop"
Name: "{group}\Stop Scigent"; Filename: "{app}\Scigent.exe"; Parameters: "--stop"; WorkingDir: "{app}"; IconFilename: "{app}\scigent.ico"
Name: "{group}\Scigent setup (credentials)"; Filename: "{app}\Scigent.exe"; Parameters: "--setup"; WorkingDir: "{app}"; IconFilename: "{app}\scigent.ico"
Name: "{group}\Scigent (console)"; Filename: "{app}\Scigent.cmd"; WorkingDir: "{app}"; IconFilename: "{app}\scigent.ico"
Name: "{userdesktop}\Scigent"; Filename: "{app}\Scigent.exe"; WorkingDir: "{app}"; IconFilename: "{app}\scigent.ico"; AppUserModelID: "Scigent.Desktop"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Run]
Filename: "{app}\Scigent.exe"; Description: "Start Scigent"; Flags: postinstall nowait skipifsilent

[UninstallRun]
; Stop a running instance first so files are not locked. User data in %LOCALAPPDATA%\Scigent and
; %APPDATA%\Scigent is intentionally kept (see packaging/README.md).
; --stop-timeout: the desktop app's shutdown memory sweep is deliberately unbounded, so allow it time.
Filename: "{app}\python\python.exe"; Parameters: "-s -E ""{app}\launcher\launch.py"" --stop --stop-timeout 600"; Flags: runhidden waituntilterminated; RunOnceId: "StopScigent"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\launcher"
Type: filesandordirs; Name: "{app}\python"

[Code]
{ Upgrading over a running Scigent would hit locked Qt/Python DLLs, and the Restart Manager could
  kill PostgreSQL uncleanly: ask the running instance to shut down first (memory sweep included). }
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Py, Script: String;
  ResultCode: Integer;
begin
  Result := '';
  Py := ExpandConstant('{app}\python\python.exe');
  Script := ExpandConstant('{app}\launcher\launch.py');
  if FileExists(Py) and FileExists(Script) then
  begin
    WizardForm.StatusLabel.Caption := 'Stopping the running Scigent...';
    Exec(Py, '-s -E "' + Script + '" --stop --stop-timeout 600', ExpandConstant('{app}'), SW_HIDE,
         ewWaitUntilTerminated, ResultCode);
    if ResultCode = 2 then  { an older launcher without --stop-timeout }
      Exec(Py, '-s -E "' + Script + '" --stop', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
end;
