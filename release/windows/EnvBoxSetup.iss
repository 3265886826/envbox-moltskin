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
AppName=EnvBox
AppVersion={#AppVersion}
AppVerName=EnvBox {#AppVersion}
AppPublisher=EnvBox
DefaultDirName={localappdata}\EnvBoxMoltskin
DefaultGroupName=EnvBox
AllowNoIcons=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
SetupIconFile=envbox.ico
UninstallDisplayIcon={app}\EnvBox.exe
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
OutputDir={#OutputDir}
OutputBaseFilename=EnvBox-{#AppVersion}-Setup-x64
ChangesEnvironment=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\EnvBox"; Filename: "{app}\EnvBox.exe"; IconFilename: "{app}\envbox.ico"
Name: "{group}\Uninstall EnvBox"; Filename: "{uninstallexe}"
Name: "{autodesktop}\EnvBox"; Filename: "{app}\EnvBox.exe"; IconFilename: "{app}\envbox.ico"; Tasks: desktopicon


[Run]
; Pre-grant Chromium AppContainer read/execute ACL during installation so first launch is instant
Filename: "{sys}\icacls.exe"; Parameters: """{app}\Browser"" /grant *S-1-15-2-1:(OI)(CI)RX /T /Q"; Flags: runhidden waituntilterminated
Filename: "{app}\EnvBox.exe"; Description: "{cm:LaunchProgram,EnvBox}"; Flags: nowait postinstall skipifsilent
