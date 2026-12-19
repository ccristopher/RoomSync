[Setup]
AppId=RoomSync.Windows
AppName=RoomSync
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\RoomSync
DefaultGroupName=RoomSync
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist
OutputBaseFilename=RoomSyncSetup
Compression=lzma2/fast
SolidCompression=yes
SetupIconFile=..\roomsync\roomsync.ico
UninstallDisplayIcon={app}\roomsync.ico
CloseApplications=yes

[Files]
Source: "..\dist\installer-runtime\*"; DestDir: "{app}\runtime"; Flags: ignoreversion recursesubdirs
Source: "model_setup.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\roomsync\roomsync.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\MicrosoftEdgeWebview2Setup.exe"; Flags: dontcopy

[Icons]
Name: "{group}\RoomSync"; Filename: "{app}\runtime\pythonw.exe"; Parameters: "-m roomsync.desktop"; IconFilename: "{app}\roomsync.ico"
Name: "{group}\RoomSync Demo"; Filename: "{app}\runtime\pythonw.exe"; Parameters: "-m roomsync.desktop --dry-run"; IconFilename: "{app}\roomsync.ico"
Name: "{group}\Set up RoomSync Beat This!"; Filename: "{app}\runtime\pythonw.exe"; Parameters: """{app}\model_setup.py"""

[Run]
Filename: "{app}\runtime\pythonw.exe"; Parameters: "-m roomsync.desktop --dry-run"; Description: "Launch RoomSync demo"; Flags: postinstall nowait skipifsilent

[Code]
const
  RuntimeKey = 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

function HasWebView(): Boolean;
var
  Version: String;
begin
  Result := ((RegQueryStringValue(HKLM32, RuntimeKey, 'pv', Version) and (Version <> '0.0.0.0')) or
             (RegQueryStringValue(HKCU, RuntimeKey, 'pv', Version) and (Version <> '0.0.0.0')));
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExitCode: Integer;
begin
  Result := '';
  if HasWebView() then
    Exit;
  ExtractTemporaryFile('MicrosoftEdgeWebview2Setup.exe');
  if not Exec(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe'), '/silent /install', '',
      SW_HIDE, ewWaitUntilTerminated, ExitCode) or not HasWebView() then
    Result := 'RoomSync needs the Microsoft Edge WebView2 Runtime. Check your connection and retry.';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ExitCode: Integer;
  Retry: Boolean;
begin
  if CurStep <> ssPostInstall then
    Exit;
  WizardForm.StatusLabel.Caption := 'Preparing Beat This! for automatic show generation...';
  repeat
    if Exec(ExpandConstant('{app}\runtime\python.exe'),
      '"' + ExpandConstant('{app}\model_setup.py') + '" --quiet', '', SW_HIDE,
      ewWaitUntilTerminated, ExitCode) and (ExitCode = 0) then
      Exit;
    Retry := False;
    if not WizardSilent then
      Retry := MsgBox('Beat This! could not be set up. Retry now, or choose Cancel to continue with demo and playback. You can finish model setup from the Start menu.',
        mbError, MB_RETRYCANCEL) = IDRETRY;
  until not Retry;
end;
