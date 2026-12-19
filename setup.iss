[Setup]
AppName=Pulse
AppVersion=1.0
AppPublisher=Pulse
; Устанавливаем в AppData\Local\Pulse, чтобы программа могла спокойно создавать папку data без прав администратора
DefaultDirName={localappdata}\Programs\Pulse
DefaultGroupName=Pulse
OutputDir=dist
OutputBaseFilename=Pulse_Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
; Берём ваш собранный Pulse.exe из папки dist
Source: "dist\Pulse.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Pulse"; Filename: "{app}\Pulse.exe"
Name: "{autodesktop}\Pulse"; Filename: "{app}\Pulse.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Pulse.exe"; Description: "{cm:LaunchProgram,Pulse}"; Flags: nowait postinstall skipifsilent
