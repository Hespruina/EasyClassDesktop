; EasyClass课易 安装脚本（Inno Setup 7）
; 版本号唯一来源：src/easyclass_sdk/__init__.py 的 __version__，
; 由 packaging/build.py 通过 /DMyAppVersion=<版本> 注入。
#ifndef MyAppVersion
  #error 未定义 MyAppVersion，请通过 python packaging/build.py 构建安装包
#endif
#define MyAppName "EasyClass课易"
#define MyAppPublisher "EasyClass"
#define MyAppExeName "EasyClassLauncher\EasyClassLauncher.exe"
#define MyAppId "{{8E4B6F2A-5C3D-4A1E-9F60-7B2C1D9E4A55}"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\EasyClassDesktop
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=EasyClassDesktop-Setup-{#MyAppVersion}
SetupIconFile=..\resources\logo.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no
AllowNoIcons=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: ".\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: checkablealone

[Dirs]
Name: "{app}\apps"

[Files]
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\install\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

; 卸载清理见文末 [UninstallRun] 与 [UninstallDelete]（结束全部核心/应用/后端进程后抹除整个 {app} 目录）

[Icons]
Name: "{autoprograms}\{#MyAppName}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\EasyClassLauncher\resources\logo.ico"; Comment: "EasyClass 课易桌面应用中心"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\EasyClassLauncher\resources\logo.ico"; Comment: "EasyClass 课易桌面应用中心"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyClassLauncher.exe /T"; Flags: runhidden; RunOnceId: "KillLauncher"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyClassPackageManager.exe /T"; Flags: runhidden; RunOnceId: "KillPackageManager"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyClassWebview.exe /T"; Flags: runhidden; RunOnceId: "KillWebview"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyClassWidgets.exe /T"; Flags: runhidden; RunOnceId: "KillWidgets"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyCore.exe /T"; Flags: runhidden; RunOnceId: "KillCore"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM Randamer.exe /T"; Flags: runhidden; RunOnceId: "KillRandamer"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM RandamerBackend.exe /T"; Flags: runhidden; RunOnceId: "KillRandamerBackend"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyCounter.exe /T"; Flags: runhidden; RunOnceId: "KillEasyCounter"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyTasks.exe /T"; Flags: runhidden; RunOnceId: "KillEasyTasks"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasySeats.exe /T"; Flags: runhidden; RunOnceId: "KillEasySeats"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyScore.exe /T"; Flags: runhidden; RunOnceId: "KillEasyScore"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyTextCounter.exe /T"; Flags: runhidden; RunOnceId: "KillEasyTextCounter"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM FloDot.exe /T"; Flags: runhidden; RunOnceId: "KillFloDot"

[UninstallDelete]
; 卸载时抹除整个安装目录：包含用户后续安装的 apps\*、运行时产物与其它 Inno 未登记文件
Type: filesandordirs; Name: "{app}"
