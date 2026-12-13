; ColabForge Windows Installer Script (Inno Setup 6)
; Installs to %LOCALAPPDATA%\Programs\ColabForge (outside OneDrive, no admin required),
; prepares Python/Node/.venv/node_modules + one-time production Next.js build for fast ~3-5s startup,
; and registers Desktop, Start Menu, and Add/Remove Programs entries.

#define MyAppName "ColabForge"
#ifndef MyAppVersion
  #define MyAppVersion "2.0.0"
#endif
#define MyAppPublisher "ColabForge"
#define MyAppURL "https://github.com/emretprk02-cpu/colabforge"

[Setup]
AppId={{8D6E41A9-2B8F-4A12-9F5C-C01ABF026E01}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
OutputDir=dist
OutputBaseFilename=ColabForge-Setup
SetupIconFile=..\apps\desktop\src-tauri\icons\icon.ico
UninstallDisplayIcon={app}\apps\desktop\src-tauri\icons\icon.ico
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible arm64
ArchitecturesInstallIn64BitMode=x64compatible arm64

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "turkish"; MessagesFile: "compiler:Languages\Turkish.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: ".git\*,.git,.venv\*,.venv,node_modules\*,node_modules,.next\*,.next,.logs\*,.logs,__pycache__\*,__pycache__,.pytest_cache\*,.pytest_cache,.ruff_cache\*,.ruff_cache,dist\*,dist,target\*,target,installer\dist\*,*.env,*.lnk"

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\launch-app.ps1"""; WorkingDir: "{app}"; IconFilename: "{app}\apps\desktop\src-tauri\icons\icon.ico"; Comment: "ColabForge - GPU AI Coding IDE"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\launch-app.ps1"""; WorkingDir: "{app}"; IconFilename: "{app}\apps\desktop\src-tauri\icons\icon.ico"; Comment: "ColabForge - GPU AI Coding IDE"; Tasks: desktopicon

[Run]
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\install-desktop-app.ps1"" -ProjectOnly"; WorkingDir: "{app}"; StatusMsg: "Preparing ColabForge runtime and optimized UI bundle (first install takes 1-3 minutes)..."; Flags: waituntilterminated
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\launch-app.ps1"""; WorkingDir: "{app}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\backend\.venv"
Type: filesandordirs; Name: "{app}\apps\web\node_modules"
Type: filesandordirs; Name: "{app}\apps\web\.next"
Type: filesandordirs; Name: "{app}\.logs"
Type: files; Name: "{app}\backend\.env"
Type: files; Name: "{app}\.env"
Type: files; Name: "{app}\ColabForge.lnk"
