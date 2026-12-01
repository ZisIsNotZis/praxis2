[Setup]
AppId=Praxis2
AppName=Praxis2
AppVersion={#Version}
DefaultDirName={localappdata}\Programs\Praxis2
DefaultGroupName=Praxis2
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
OutputDir=..\.tmp\release
OutputBaseFilename=Praxis2-{#Version}-Windows-x64-Setup
UninstallDisplayName=Praxis2
Compression=lzma2
SolidCompression=yes

[Files]
Source: "..\.tmp\windows-runtime\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
Name: "{userdocs}\Praxis2"; Flags: uninsneveruninstall

[Icons]
Name: "{group}\Praxis2"; Filename: "{app}\python.exe"; Parameters: "-m praxis2 serve --open --root ""{userdocs}\Praxis2"""; WorkingDir: "{app}"
