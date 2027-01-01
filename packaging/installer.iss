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
; 仅在「浏览…」选目录时由 Inno 自动追加末级目录 EasyClassDesktop；
; 用户在路径框手输或 /DIR= 时不会追加，[Code] 的 NormalizeInstallDir 负责补齐。
AppendDefaultDirName=yes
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
; EasyClassUpdater：仅存在于安装程序内 —— 释放到临时目录（[Code] 里
; ExtractTemporaryFiles 调起），安装完成后随临时目录清理，不落地 {app}。
; Nuitka standalone 产物依赖同目录运行时（python313.dll 等），必须整目录打包，
; 在 {tmp}\EasyClassUpdater 下保持 .dist 原布局；放在 [Files] 顶部以缩短
; solid 压缩下的按需解压耗时。
Source: "..\dist\updater\*"; DestDir: "{tmp}\EasyClassUpdater"; Flags: dontcopy noencryption recursesubdirs createallsubdirs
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
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM EasyClassAdministratorTool.exe /T"; Flags: runhidden; RunOnceId: "KillAdministratorTool"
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
; 抹除整个 {app}，连同 apps\ 下后续安装的应用与运行时产物一并清理，避免残留。
; 安全性由安装前目录规整保证：NormalizeInstallDir 与 updater 的 layout 修复
; 会把安装目录落在独立子目录 EasyClassDesktop 内，不会波及用户自己的文件。
Type: filesandordirs; Name: "{app}"

[Code]
const
  AutostartRunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';
  AutostartValueName = 'EasyClassDesktop';
  AdminTaskName = 'EasyClassDesktopAdmin';
  UacPolicyKey = 'SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System';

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

function AdminToolExePath(): String;
begin
  Result := ExpandConstant('{app}\EasyClassAdministratorTool\EasyClassAdministratorTool.exe');
end;

function UacPromptDisabled(): Boolean;
var
  Value: DWORD;
begin
  Result := False;
  if RegQueryDWordValue(HKLM, UacPolicyKey, 'EnableLUA', Value) and (Value = 0) then
    Result := True;
  if RegQueryDWordValue(HKLM, UacPolicyKey, 'ConsentPromptBehaviorAdmin', Value) and (Value = 0) then
    Result := True;
end;

function IsAdminAutostartInstalled(): Boolean;
var
  ResultCode: Integer;
begin
  Result := False;
  if not FileExists(ExpandConstant('{sys}\schtasks.exe')) then
    Exit;
  if Exec(ExpandConstant('{sys}\schtasks.exe'), '/Query /TN ' + AdminTaskName,
          '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := ResultCode = 0;
end;

function InstallAdminAutostart(): Boolean;
var
  ResultCode: Integer;
begin
  Result := False;
  if not FileExists(AdminToolExePath()) then
    Exit;
  if ShellExec('runas', AdminToolExePath(),
               '--install-autostart --launcher-exe "' + AutostartExePath() + '"',
               ExtractFileDir(AdminToolExePath()), SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := (ResultCode = 0) and IsAdminAutostartInstalled();
end;

function RemoveAdminAutostart(): Boolean;
var
  ResultCode: Integer;
begin
  Result := True;
  if not IsAdminAutostartInstalled() then
    Exit;
  if not FileExists(AdminToolExePath()) then
  begin
    Result := False;
    Exit;
  end;
  if ShellExec('runas', AdminToolExePath(), '--uninstall-autostart',
               ExtractFileDir(AdminToolExePath()), SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := (ResultCode = 0) or (not IsAdminAutostartInstalled())
  else
    Result := not IsAdminAutostartInstalled();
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

// ==================== EasyClassUpdater：安装前数据自检 / 迁移 / 修复 ====================
//
// 释放文件之前运行：目录整理 + 损坏检测 + 链式迁移（0.0.6→0.0.7→…逐级进位）
// 全部在 <数据根>_updating 副本上执行，成功后删原目录、副本改名 —— 原子替换，
// 原目录全程不动，任何失败都可安全重试。退出码协议见 updater 模块文档。
const
  UpdaterExitOk = 0;
  UpdaterExitCorrupt = 10;
  UpdaterExitRepairFailed = 20;
  UpdaterExitError = 30;
  UpdaterExitLayoutCancelled = 40;
  UpdaterExitLayoutRepaired = 41;
  UpdaterExitLayoutUnsafe = 42;

function DataRootDir(): String;
var
  EnvDir: String;
begin
  // 与应用侧 paths.data_root() 一致：EASYCLASS_DATA_DIR 优先，其次默认位置
  EnvDir := Trim(GetEnv('EASYCLASS_DATA_DIR'));
  if EnvDir <> '' then
    Result := EnvDir
  else
    Result := ExpandConstant('{localappdata}\EasyClassDesktop');
end;

function UpdaterExePath(): String;
begin
  Result := ExpandConstant('{tmp}\EasyClassUpdater\EasyClassUpdater.exe');
end;

function RunUpdater(const Params: String; var ExitCode: Integer): Boolean;
begin
  Result := Exec(UpdaterExePath(), Params, ExtractFileDir(UpdaterExePath()),
                 SW_SHOW, ewWaitUntilTerminated, ExitCode);
end;

function JoinPath(const Base, Child: String): String;
begin
  if (Length(Base) > 0) and (Base[Length(Base)] = '\') then
    Result := Base + Child
  else
    Result := Base + '\' + Child;
end;

{ 目录里是否已经存在 EasyClass 程序内容（历史安装或升级场景） }
function IsEasyClassInstallDir(const Dir: String): Boolean;
begin
  Result := FileExists(JoinPath(Dir, 'EasyClassLauncher\EasyClassLauncher.exe'))
         or DirExists(JoinPath(Dir, 'EasyCore'))
         or DirExists(JoinPath(Dir, 'EasyClassLauncher'))
         or DirExists(JoinPath(Dir, 'apps'));
end;

{ 规范化安装目录：确保 EasyClass 始终落在独立子目录 EasyClassDesktop 中。
  已是既有安装目录时保持原样，交给 updater 的 layout 检查决定是否迁移。 }
function NormalizeInstallDir(const Dir: String): String;
var
  D, Leaf: String;
begin
  D := Trim(Dir);
  while (Length(D) > 3) and (D[Length(D)] = '\') do
    Delete(D, Length(D), 1);
  if D = '' then
  begin
    Result := Dir;
    Exit;
  end;
  if IsEasyClassInstallDir(D) then
  begin
    Result := D;
    Exit;
  end;
  Leaf := ExtractFileName(D);
  if CompareText(Leaf, 'EasyClassDesktop') = 0 then
    Result := D
  else
    Result := JoinPath(D, 'EasyClassDesktop');
end;

{ 目录页点「下一步」时规范化用户手输的路径（Inno 的 AppendDefaultDirName
  只对「浏览…」按钮生效）。升级时页面通常被隐藏，PrepareToInstall 兜底。 }
function NextButtonClick(CurPageID: Integer): Boolean;
var
  Normalized: String;
begin
  Result := True;
  if CurPageID = wpSelectDir then
  begin
    Normalized := NormalizeInstallDir(WizardForm.DirEdit.Text);
    if CompareText(Normalized, WizardForm.DirEdit.Text) <> 0 then
      WizardForm.DirEdit.Text := Normalized;
  end;
  if CurPageID = AutostartFirstPage.ID then
  begin
    if AutostartFirstPage.Values[1] and (not AutostartFirstPage.Values[0]) then
    begin
      MsgBox('“以管理员权限自启动”需要同时勾选“开机自动启动”。', mbInformation, MB_OK);
      AutostartFirstPage.Values[1] := False;
      Result := False;
    end;
  end
  else if CurPageID = AutostartUpgradePage.ID then
  begin
    if AutostartUpgradePage.Values[1] and (not AutostartUpgradePage.Values[0]) then
    begin
      MsgBox('“以管理员权限自启动”需要同时勾选“开机自动启动”。', mbInformation, MB_OK);
      AutostartUpgradePage.Values[1] := False;
      Result := False;
    end;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  DataRoot, Action, TargetDir: String;
  ExitCode, Choice, Retries: Integer;
begin
  Result := '';

  // 整目录释放（含 python313.dll 等运行时），通配符在 Inno 7 下递归覆盖子目录；
  // 安装目录安全检查与数据迁移都依赖它，必须在最前面执行
  ExtractTemporaryFiles('{tmp}\EasyClassUpdater\*');

  // ---- 安装目录规范化（兜底静默安装 /DIR= 等跳过目录页的路径） ----
  TargetDir := NormalizeInstallDir(WizardDirValue);
  if CompareText(TargetDir, WizardDirValue) <> 0 then
    WizardForm.DirEdit.Text := TargetDir;

  // ---- 安装目录安全：盘符根 / 混装外部目录检测，必要时迁移到子目录 ----
  // 0 安全 / 40 用户取消 / 41 已迁移 / 42 拒绝修复且风险未消除 / 其它 异常
  if WizardSilent then
    Action := 'layout --install-dir "' + TargetDir + '" --silent'
  else
    Action := 'layout --install-dir "' + TargetDir + '"';
  if not RunUpdater(Action, ExitCode) then
  begin
    Result := '安装目录安全检查程序启动失败，安装已终止（未改动任何文件）。';
    Exit;
  end;
  if ExitCode = UpdaterExitLayoutCancelled then
  begin
    Result := '已取消安装：安装目录存在误删风险且未修复。';
    Exit;
  end;
  if ExitCode = UpdaterExitLayoutUnsafe then
  begin
    Result := '已终止安装：安装目录存在误删风险且未修复。请点击「是」立即修复，' +
              '或手动把 EasyClass 迁移到独立子目录后重试。';
    Exit;
  end;
  if ExitCode = UpdaterExitLayoutRepaired then
  begin
    // updater 已把程序内容复制到 <原安装目录>\EasyClassDesktop，
    // 并同步更新注册表、快捷方式与开机自启动；本次及后续安装都进该子目录
    TargetDir := JoinPath(TargetDir, 'EasyClassDesktop');
    WizardForm.DirEdit.Text := TargetDir;
  end
  else if ExitCode <> UpdaterExitOk then
  begin
    Result := '安装目录安全检查 / 迁移失败（退出码 ' + IntToStr(ExitCode) +
              '），安装已终止（原文件未被删除）。';
    Exit;
  end;

  DataRoot := DataRootDir();
  // 首次安装（无数据根且无上次替换遗留的副本/备份）不需要数据迁移；
  // 原目录缺失但有残留副本时仍要调用 run，由 updater 先恢复再继续。
  if (not DirExists(DataRoot))
     and (not DirExists(DataRoot + '_updating'))
     and (not DirExists(DataRoot + '_updating_prev')) then
    Exit;

  // 第一阶段：只读检测（0 健康 / 10 损坏 / 30 自身异常）
  if not RunUpdater('check --data-root "' + DataRoot + '"', ExitCode) then
  begin
    Result := '数据自检程序启动失败，安装已终止。原始数据未被改动，可重新运行安装程序重试。';
    Exit;
  end;

  if ExitCode = UpdaterExitOk then
  begin
    // 健康：直接执行迁移 + 原子替换
    if not RunUpdater('run --data-root "' + DataRoot + '"', ExitCode) then
    begin
      Result := '数据迁移程序启动失败，安装已终止（原始数据未被改动）。';
      Exit;
    end;
    if ExitCode = UpdaterExitOk then
      Exit;
    if ExitCode <> UpdaterExitCorrupt then
    begin
      Result := '数据迁移程序异常退出（退出码 ' + IntToStr(ExitCode) +
                '），安装已终止（原始数据未被改动）。';
      Exit;
    end;
    // 返回 10：自检后数据状态发生变化被判定损坏，按下方损坏处置流程继续
  end
  else if ExitCode <> UpdaterExitCorrupt then
  begin
    // 自身异常：交互式询问，静默一律终止
    if WizardSilent then
    begin
      Result := '数据自检程序异常退出（退出码 ' + IntToStr(ExitCode) +
                '），已终止安装（原始数据未被改动）。';
      Exit;
    end;
    if MsgBox('数据自检程序异常退出（退出码 ' + IntToStr(ExitCode) +
              '）。原始数据未被改动。是否仍继续安装？',
              mbError, MB_YESNO) = IDNO then
      Result := '用户取消安装：数据自检程序异常。';
    Exit;
  end;

  // 检测到数据损坏：静默安装直接终止（退出码由部署脚本处理）；交互式弹三选项重试环
  if WizardSilent then
  begin
    Result := '静默模式下检测到本地数据损坏，已终止安装（原始数据未被改动）。' +
              '请以交互方式重新运行安装程序，选择「尝试修复」或「重置损坏部分」。';
    Exit;
  end;

  Retries := 0;
  while True do
  begin
    // MsgBox 三按钮映射：是=尝试修复 / 否=重置损坏部分 / 取消=取消安装
    Choice := MsgBox(
      '安装前自检发现本地数据损坏。'#13#10 +
      '「是」尝试修复：损坏页丢弃，其余数据保留，自动重试安装'#13#10 +
      '「否」重置损坏部分：本地名单等数据将重建，损坏文件会先备份'#13#10 +
      '「取消」终止安装（原始数据未被改动）',
      mbError, MB_YESNOCANCEL);
    if Choice = IDCANCEL then
    begin
      Result := '用户取消安装：检测到数据损坏（原始数据未被改动）。';
      Exit;
    end;
    if Choice = IDYES then
      Action := '--corrupt-action repair'
    else
      Action := '--corrupt-action reset';

    if not RunUpdater('run --data-root "' + DataRoot + '" ' + Action, ExitCode) then
    begin
      Retries := Retries + 1;
      if Retries >= 3 then
      begin
        Result := '数据迁移程序启动失败，安装已终止（原始数据未被改动）。';
        Exit;
      end;
      Continue;
    end;

    if ExitCode = UpdaterExitOk then
      Exit;  // 修复/重置成功并完成迁移替换，继续安装
    if ExitCode = UpdaterExitRepairFailed then
    begin
      Retries := Retries + 1;
      if Retries >= 3 then
      begin
        Result := '数据修复后仍存在损坏，安装已终止（原始数据未被改动，损坏文件已备份）。';
        Exit;
      end;
      Continue;  // 修复失败：再弹三选项
    end;
    Result := '数据迁移程序异常退出（退出码 ' + IntToStr(ExitCode) +
              '），安装已终止（原始数据未被改动）。';
    Exit;
  end;
end;

procedure InitializeWizard();
var
  UacTip: String;
begin
  if UacPromptDisabled() then
    UacTip := #13#10 + '注意：当前系统 UAC 设置为不提示，提权时不会弹出确认框。'
  else
    UacTip := '';

  // 首次安装：复选框，默认仅勾选普通开机自启动
  // 锚点用 wpSelectDir（插入其后）：组件页与程序组页被跳过，实际显示在「附加任务」页之前
  AutostartFirstPage := CreateInputOptionPage(
    wpSelectDir,
    '开机自动启动',
    '是否开机自动启动 EasyClass 后台服务？',
    '开机后在后台静默运行 EasyClass 服务，不弹出主窗口。“以管理员权限自启动”需要先勾选“开机自动启动”，安装结束前会申请一次 UAC 创建计划任务。安装后可在应用中心左下角的设置中更改。' + UacTip,
    False, False);
  AutostartFirstPage.Add('开机自动启动 EasyClass 后台服务');
  AutostartFirstPage.Add('以管理员权限自启动（需先勾选上一项）');
  AutostartFirstPage.Values[0] := True;
  AutostartFirstPage.Values[1] := False;

  // 覆盖安装 / 升级：两个复选框，初值按当前自启动状态
  AutostartUpgradePage := CreateInputOptionPage(
    wpSelectDir,
    '开机自动启动',
    'EasyClass 后台服务',
    '检测到已安装的 EasyClass。以下选项已按当前自启动状态预选，安装后可在应用中心左下角的设置中更改。“以管理员权限自启动”需要同时勾选“开机自动启动”。' + UacTip,
    False, False);
  AutostartUpgradePage.Add('开机自动启动 EasyClass 后台服务');
  AutostartUpgradePage.Add('以管理员权限自启动（需先勾选上一项）');
  if IsAdminAutostartInstalled() then
  begin
    AutostartUpgradePage.Values[0] := True;
    AutostartUpgradePage.Values[1] := True;
  end
  else
  begin
    AutostartUpgradePage.Values[0] := IsUpgradeAutostartEnabled();
    AutostartUpgradePage.Values[1] := False;
  end;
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
  MainAutostart, AdminAutostart, HadAdminTask: Boolean;
begin
  if CurStep = ssPostInstall then
  begin
    HadAdminTask := IsAdminAutostartInstalled();
    if WizardSilent then
    begin
      if IsUpgradeInstall() then
      begin
        // 静默升级保持原有状态
        MainAutostart := IsUpgradeAutostartEnabled() or HadAdminTask;
        AdminAutostart := HadAdminTask;
      end
      else
      begin
        // 静默首次安装：默认普通自启，不主动弹 UAC
        MainAutostart := True;
        AdminAutostart := False;
      end;
    end
    else if IsUpgradeInstall() then
    begin
      MainAutostart := AutostartUpgradePage.Values[0];
      AdminAutostart := MainAutostart and AutostartUpgradePage.Values[1];
    end
    else
    begin
      MainAutostart := AutostartFirstPage.Values[0];
      AdminAutostart := MainAutostart and AutostartFirstPage.Values[1];
    end;

    if MainAutostart and AdminAutostart then
    begin
      if InstallAdminAutostart() then
      begin
        RegDeleteValue(HKCU, AutostartRunKey, AutostartValueName);
      end
      else if IsAdminAutostartInstalled() then
      begin
        // 原有管理员任务仍在（例如升级时取消 UAC），不写入普通 Run，避免双重自启动
        if not WizardSilent then
          MsgBox('未能重建管理员自启计划任务（可能取消了 UAC 授权）。原有计划任务仍然保留，EasyClass 仍会以管理员权限自启动。', mbInformation, MB_OK);
      end
      else
      begin
        // 回退普通自启
        RegWriteStringValue(HKCU, AutostartRunKey, AutostartValueName, AutostartCommand());
        if not WizardSilent then
          MsgBox('未能创建管理员自启计划任务（可能取消了 UAC 授权）。已回退为普通开机自启动。', mbInformation, MB_OK);
      end;
    end
    else
    begin
      if MainAutostart then
        RegWriteStringValue(HKCU, AutostartRunKey, AutostartValueName, AutostartCommand())
      else
        RegDeleteValue(HKCU, AutostartRunKey, AutostartValueName);
      if HadAdminTask then
      begin
        if not RemoveAdminAutostart() then
          MsgBox('未能移除原有的管理员自启计划任务 ' + AdminTaskName + '，请稍后打开“任务计划程序”手动删除。', mbError, MB_OK);
      end;
    end;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    if IsAdminAutostartInstalled() then
    begin
      if not RemoveAdminAutostart() then
        MsgBox('未能移除管理员自启计划任务 ' + AdminTaskName + '。请打开“任务计划程序”手动删除该任务。', mbError, MB_OK);
    end;
    RegDeleteValue(HKCU, AutostartRunKey, AutostartValueName);
  end;
end;
