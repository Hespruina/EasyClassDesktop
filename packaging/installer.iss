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

[Code]
const
  AutostartRunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';
  AutostartValueName = 'EasyClassDesktop';

var
  AutostartFirstPage: TInputOptionWizardPage;
  AutostartUpgradePage: TInputOptionWizardPage;

function AutostartExePath(): String;
begin
  Result := ExpandConstant('{app}\EasyClassLauncher\EasyClassLauncher.exe');
end;

function AutostartCommand(): String;
begin
  Result := '"' + AutostartExePath() + '" --daemon';
end;

function ExeFromCommand(const Command: String): String;
var
  S: String;
  P: Integer;
begin
  S := Trim(Command);
  if Length(S) = 0 then
  begin
    Result := '';
    Exit;
  end;
  if S[1] = '"' then
  begin
    Delete(S, 1, 1);
    P := Pos('"', S);
    if P > 0 then
      S := Copy(S, 1, P - 1);
    Result := S;
  end
  else
  begin
    P := Pos(' ', S);
    if P > 0 then
      Result := Copy(S, 1, P - 1)
    else
      Result := S;
  end;
end;

function IsUpgradeInstall(): Boolean;
var
  Key: String;
begin
  Key := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{8E4B6F2A-5C3D-4A1E-9F60-7B2C1D9E4A55}_is1';
  Result := RegKeyExists(HKCU, Key) or RegKeyExists(HKLM, Key) or RegKeyExists(HKLM32, Key);
end;

function IsUpgradeAutostartEnabled(): Boolean;
var
  Value: String;
begin
  Result := False;
  if not RegQueryStringValue(HKCU, AutostartRunKey, AutostartValueName, Value) then
    Exit;
  Result := CompareText(ExeFromCommand(Value), AutostartExePath()) = 0;
end;

procedure InitializeWizard();
begin
  // 首次安装：是/否单选，默认「是」
  // 锚点用 wpSelectDir（插入其后）：组件页与程序组页被跳过，实际显示在「附加任务」页之前
  AutostartFirstPage := CreateInputOptionPage(
    wpSelectDir,
    '开机自动启动',
    '是否开机自动启动 EasyClass 后台服务？',
    '开机后在后台静默运行 EasyClass 服务，不弹出主窗口。安装后可在应用中心左下角的设置中更改。',
    True, False);
  AutostartFirstPage.Add('是，开机自动启动 EasyClass 后台服务');
  AutostartFirstPage.Add('否，暂不开启');
  AutostartFirstPage.SelectedValueIndex := 0;

  // 覆盖安装 / 升级：复选框，初值按当前自启动状态（路径一致才算开启）
  AutostartUpgradePage := CreateInputOptionPage(
    wpSelectDir,
    '开机自动启动',
    'EasyClass 后台服务',
    '检测到已安装的 EasyClass。以下选项已按当前自启动状态预选，安装后可在应用中心左下角的设置中更改。',
    False, False);
  AutostartUpgradePage.Add('开机自动启动 EasyClass 后台服务');
  AutostartUpgradePage.Values[0] := IsUpgradeAutostartEnabled();
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  if PageID = AutostartFirstPage.ID then
    Result := IsUpgradeInstall()
  else if PageID = AutostartUpgradePage.ID then
    Result := not IsUpgradeInstall()
  else
    Result := False;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  AutostartEnabled: Boolean;
begin
  if CurStep = ssPostInstall then
  begin
    if WizardSilent then
      AutostartEnabled := True
    else if IsUpgradeInstall() then
      AutostartEnabled := AutostartUpgradePage.Values[0]
    else
      AutostartEnabled := AutostartFirstPage.SelectedValueIndex = 0;

    if AutostartEnabled then
      RegWriteStringValue(HKCU, AutostartRunKey, AutostartValueName, AutostartCommand())
    else
      RegDeleteValue(HKCU, AutostartRunKey, AutostartValueName);
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    RegDeleteValue(HKCU, AutostartRunKey, AutostartValueName);
end;
