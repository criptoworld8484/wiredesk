#define AppName "WireDesk"
#define AppVersion "0.1.5"
#define AppPublisher "WireDesk"
#define AppExeName "wiredesk-server.exe"

[Setup]
AppId={{7E8B6E4A-2A4C-4D9E-9A55-7B1F4E2D8C10}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=admin
OutputDir=..\..\dist
OutputBaseFilename=WireDesk-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=wiredesk.ico
UninstallDisplayIcon={app}\{#AppExeName}

[Files]
Source: "..\..\server-win\target\release\{#AppExeName}"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Parameters: "--tray"; IconFilename: "{app}\{#AppExeName}"
Name: "{group}\Connection Info"; Filename: "{app}\{#AppExeName}"; Parameters: "--show-info"; IconFilename: "{app}\{#AppExeName}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"

[Registry]
Root: HKLM; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "WireDesk"; ValueData: """{app}\{#AppExeName}"" --tray"; Flags: uninsdeletevalue

[Run]
Filename: "cmd.exe"; Parameters: "/c mkdir ""{commonappdata}\WireDesk"" 2>nul & icacls ""{commonappdata}\WireDesk"" /inheritance:r /grant:r ""*S-1-5-18:(OI)(CI)F"" ""*S-1-5-32-544:(OI)(CI)F"" ""*S-1-5-32-545:(OI)(CI)RX"""; StatusMsg: "Securing WireDesk configuration directory..."; Flags: runhidden waituntilterminated
Filename: "{app}\{#AppExeName}"; Parameters: "--install-service"; StatusMsg: "Installing WireDesk Windows Service (Lock Screen & UAC support)..."; Flags: runhidden waituntilterminated
Filename: "{app}\{#AppExeName}"; Parameters: "--tray"; Description: "Launch WireDesk tray icon"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallRun]
Filename: "{app}\{#AppExeName}"; Parameters: "--uninstall-service"; Flags: runhidden waituntilterminated; RunOnceId: "UninstallWireDeskService"
Filename: "taskkill.exe"; Parameters: "/F /IM {#AppExeName}"; Flags: runhidden waituntilterminated; RunOnceId: "KillWireDeskTray"

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  I: Integer;
begin
  // Stop existing service and tray processes before overwriting wiredesk-server.exe on upgrade.
  Exec('sc.exe', 'stop WireDesk', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  for I := 1 to 10 do
  begin
    if (not Exec('taskkill.exe', '/F /IM {#AppExeName}', '', SW_HIDE, ewWaitUntilTerminated, ResultCode))
       or (ResultCode = 128) then
      Break;
    Sleep(300);
  end;
  Sleep(200);
  Result := '';
end;
