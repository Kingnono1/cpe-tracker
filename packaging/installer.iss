#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{F67D8C56-7D49-4076-A02B-E91C87A454BC}
AppName=CPE 实时路测轨迹追踪
AppVersion={#AppVersion}
AppPublisher=CPE Tracker
DefaultDirName={autopf}\CPE-Tracker
DefaultGroupName=CPE-Tracker
DisableProgramGroupPage=yes
OutputDir=..\..\release
OutputBaseFilename=CPE-Tracker-{#AppVersion}-Setup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\CPE-Tracker.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
MinVersion=10.0
CloseApplications=yes
UsePreviousAppDir=yes

[Files]
Source: "..\dist\CPE-Tracker\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\CPE 路测"; Filename: "{app}\CPE-Tracker.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\CPE 路测"; Filename: "{app}\CPE-Tracker.exe"; WorkingDir: "{app}"

[Run]
Filename: "{app}\CPE-Tracker.exe"; Description: "启动 CPE 路测"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\_internal"
Type: files; Name: "{app}\CPE-Tracker.exe"
