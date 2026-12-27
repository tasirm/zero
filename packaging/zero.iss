; Zero Desktop AI - Inno Setup installer script
;
; Per-user install (no administrator rights, no UAC prompt): installs to
; %LOCALAPPDATA%\Programs\Zero, creates Start Menu / optional Desktop
; shortcuts, registers a normal uninstaller, and offers optional
; autostart at logon. User data in %USERPROFILE%\.zero-ai is left alone
; on uninstall so settings, history, and stored keys survive upgrades.
;
; Build (from the repository root, after building dist\Zero.exe):
;   ISCC.exe /DMyAppVersion=1.5.0 packaging\zero.iss
; or simply run packaging\build_installer.ps1 -Version 1.5.0
;
; MyAppVersion is a placeholder default only; release builds must pass
; /DMyAppVersion=<semver> matching the git tag (see packaging\README.md).

#ifndef MyAppVersion
  #define MyAppVersion "0.0.0-dev"
#endif
#ifndef MyAppExe
  #define MyAppExe "..\dist\Zero.exe"
#endif

#define MyAppName "Zero"
#define MyAppPublisher "Tasir"
#define MyAppURL "https://github.com/tasirm/zero"
#define MyAppExeName "Zero.exe"

[Setup]
; Keep this AppId stable forever: it is how Windows/winget recognise
; upgrades and the uninstall entry.
AppId={{6E3CDB08-3AC2-45E4-AA9E-AD70CC7CCBCC}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
VersionInfoVersion={#MyAppVersion}
VersionInfoProductName={#MyAppName}
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription=Zero Desktop AI - voice and screen agent for Windows

; Per-user install: no elevation, installs under LocalAppData.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0

OutputDir=..\dist
OutputBaseFilename=Zero-{#MyAppVersion}-setup
SetupIconFile=..\assets\zero.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
; SignTool is intentionally not configured here: no certificate is
; available yet. See "Code signing" in packaging\README.md for the
; signtool step to add once a certificate exists.

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked
Name: "autostart"; Description: "Start Zero automatically when I sign in to Windows"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
Source: "{#MyAppExe}"; DestDir: "{app}"; DestName: "{#MyAppExeName}"; Flags: ignoreversion
; Bundled icons/assets (also embedded in the exe; kept on disk for shortcuts).
Source: "..\assets\zero.ico"; DestDir: "{app}\assets"; Flags: ignoreversion
Source: "..\assets\zero_icon.png"; DestDir: "{app}\assets"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\zero.ico"; Comment: "Zero Desktop AI"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\zero.ico"; Tasks: desktopicon
; Autostart uses the per-user Startup folder so uninstall removes it too.
Name: "{userstartup}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\zero.ico"; Tasks: autostart

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName} now"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Remove only files the installer/app created inside {app}. Deliberately
; NOT %USERPROFILE%\.zero-ai: config, history, and keys are user data.
Type: filesandordirs; Name: "{app}\assets"
Type: dirifempty; Name: "{app}"
