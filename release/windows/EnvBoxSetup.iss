; EnvBox Windows x64 Installer (Inno Setup 6)
; Produces: EnvBox-<Version>-Setup-x64.exe (per-user install, zero UAC prompt required)
;
; Build via release\windows\build_release.ps1 or directly:
;   ISCC.exe /DAppVersion=158.0.8127.88 /DBundleDir=dist\EnvBox-158.0.8127.88-Windows-x64 release\windows\EnvBoxSetup.iss

#ifndef AppVersion
  #define AppVersion "158.0.8127.88"
#endif
#ifndef BundleDir
  #define BundleDir "..\..\dist\EnvBox-" + AppVersion + "-Windows-x64"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\dist"
#endif

[Setup]
AppId={{568F81C7-52E8-4AED-BA50-68270A68CA02}
AppName=多开盒 DuoBox
AppVersion={#AppVersion}
AppVerName=多开盒 DuoBox {#AppVersion}
AppPublisher=多开盒 DuoBox
DefaultDirName={localappdata}\EnvBoxMoltskin
DefaultGroupName=多开盒 DuoBox
AllowNoIcons=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
SetupIconFile=duobox.ico
UninstallDisplayIcon={app}\DuoBox.exe
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
OutputDir={#OutputDir}
OutputBaseFilename=DuoBox-{#AppVersion}-Setup-x64
ChangesEnvironment=no
; We stop our own processes ourselves in PrepareToInstall (path-matched);
; Restart Manager would otherwise pop the "unable to close applications" dialog
; because background pythonw/chrome processes hold files and have no window.
CloseApplications=no
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[InstallDelete]
Type: files; Name: "{app}\EnvBox.exe"
Type: files; Name: "{autodesktop}\EnvBox.lnk"
Type: files; Name: "{group}\EnvBox.lnk"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\多开盒 DuoBox"; Filename: "{app}\DuoBox.exe"; IconFilename: "{app}\duobox.ico"
Name: "{group}\Uninstall 多开盒 DuoBox"; Filename: "{uninstallexe}"
Name: "{autodesktop}\多开盒 DuoBox"; Filename: "{app}\DuoBox.exe"; IconFilename: "{app}\duobox.ico"; Tasks: desktopicon


[Run]
; Pre-grant Chromium AppContainer read/execute ACL during installation so first launch is instant
Filename: "{sys}\icacls.exe"; Parameters: """{app}\Browser"" /grant *S-1-15-2-1:(OI)(CI)RX /T /Q"; Flags: runhidden waituntilterminated
Filename: "{app}\DuoBox.exe"; Description: "{cm:LaunchProgram,多开盒 DuoBox}"; Flags: nowait postinstall skipifsilent

[Code]
{ Stop EnvBox processes that hold install files: EnvBox.exe launcher, the
  panel pythonw/python, environment chrome.exe and sing-box.exe. Matching is
  by executable path under the install dir (or the Moltskin data dir where
  sing-box lives), so the user's own Chrome/Python elsewhere is never touched. }
procedure KillEnvBoxProcesses;
var
  ScriptPath, Script: String;
  ResultCode: Integer;
begin
  ScriptPath := ExpandConstant('{tmp}\envbox-kill.ps1');
  Script :=
    'param([string]$App)' + #13#10 +
    '$roots = @($App, (Join-Path $env:LOCALAPPDATA ''Moltskin''))' + #13#10 +
    '$names = @(''DuoBox.exe'',''EnvBox.exe'',''pythonw.exe'',''python.exe'',''chrome.exe'',''sing-box.exe'')' + #13#10 +
    'function Get-Targets {' + #13#10 +
    '  Get-CimInstance Win32_Process | Where-Object {' + #13#10 +
    '    $proc = $_' + #13#10 +
    '    if (-not $proc.ExecutablePath) { return $false }' + #13#10 +
    '    if ($names -notcontains $proc.Name) { return $false }' + #13#10 +
    '    foreach ($root in $roots) {' + #13#10 +
    '      if ($proc.ExecutablePath.StartsWith($root.TrimEnd(''\'') + ''\'', [System.StringComparison]::OrdinalIgnoreCase)) { return $true }' + #13#10 +
    '    }' + #13#10 +
    '    return $false' + #13#10 +
    '  }' + #13#10 +
    '}' + #13#10 +
    '$targets = @(Get-Targets)' + #13#10 +
    'foreach ($t in $targets) {' + #13#10 +
    '  try { $gp = Get-Process -Id $t.ProcessId -ErrorAction Stop; [void]$gp.CloseMainWindow() } catch {}' + #13#10 +
    '}' + #13#10 +
    'if ($targets.Count -gt 0) { Start-Sleep -Seconds 2 }' + #13#10 +
    'for ($i = 0; $i -lt 20; $i++) {' + #13#10 +
    '  $left = @(Get-Targets)' + #13#10 +
    '  if ($left.Count -eq 0) { break }' + #13#10 +
    '  foreach ($t in $left) { try { Stop-Process -Id $t.ProcessId -Force -ErrorAction Stop } catch {} }' + #13#10 +
    '  Start-Sleep -Milliseconds 500' + #13#10 +
    '}' + #13#10 +
    'exit 0' + #13#10;
  if SaveStringToFile(ScriptPath, Script, False) then
    Exec('powershell.exe',
      '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + ScriptPath + '" -App "' + ExpandConstant('{app}') + '"',
      '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  KillEnvBoxProcesses;
  Result := '';
end;

function InitializeUninstall: Boolean;
begin
  KillEnvBoxProcesses;
  Result := True;
end;
