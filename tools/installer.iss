; Inno Setup script, compiled by tools/build_exe.py.
; AppVersion, SourceDir and OutputDir come from the command line.

#define AppName "openttdgen"
#define AppExe "openttdgen.exe"

[Setup]
AppId={{D78D2248-9483-45DD-826F-E7E8FBD05528}
AppName={#AppName}
AppVersion={#AppVersion}
; Per user, so the app can write its settings and caches beside the exe.
PrivilegesRequired=lowest
DefaultDirName={autopf}\{#AppName}
DisableProgramGroupPage=yes
UninstallDisplayIcon={app}\{#AppExe}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename={#AppName}-{#AppVersion}-setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
; Settings and caches are made at runtime and never shipped.
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "\demcache,\pmtilescache,\scenarios,\openttdgen.yaml"; Flags: recursesubdirs ignoreversion
; Scenario files are the user's to edit, so an update keeps them.
Source: "{#SourceDir}\scenarios\*.yaml"; DestDir: "{app}\scenarios"; Flags: recursesubdirs onlyifdoesntexist uninsneveruninstall

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent
