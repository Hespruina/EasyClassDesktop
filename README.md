# EasyClassDesktop

EasyClass 课易桌面端：把 [EasyClass 课易](https://easyclass.zhrhello.top/) 的在线教学工具打包成一个 Windows 原生桌面应用中心。

它由一个常驻的桌面协调器统一管理账号、窗口、托盘、通知、应用安装与后台服务，再以「独立应用」的形式承载易点名、易计票、易任务、易排座、易积分、易字数与桌面悬浮球「易点 FloDot」。每个工具既可以使用云端数据，也可以离线使用本地数据（本地名单、本地计票 / 任务 / 积分 / 座位表），云端主站不可用时自动切换备用地址。

- 平台：Windows 10/11 x64（窗口基于 WebView2 / EdgeChromium，界面层使用 PySide6）
- 技术栈：Python 3.13 · Flask + flask-sock · pywebview · PySide6 · SQLite
- 打包：Nuitka（standalone，MSVC）+ Inno Setup
- 许可证：GPL-3.0（见 [LICENSE](LICENSE)）

---

## 目录

- [核心特性](#核心特性)
- [应用一览](#应用一览)
- [系统架构](#系统架构)
- [数据目录、配置与环境变量](#数据目录配置与环境变量)
- [应用包规范](#应用包规范)
- [开发指南](#开发指南)
- [构建与发布](#构建与发布)
- [测试](#测试)
- [日志与故障排查](#日志与故障排查)
- [安全说明](#安全说明)

---

## 核心特性

- **应用中心**：主窗口（课易应用中心）展示已安装应用与账号状态，支持启动、卸载、检测并一键更新有云端新版本的组件、打开安装页浏览云端应用目录并一键安装 / 升级，安装与更新进度通过 WebSocket 实时推送。
- **开机自启动**：安装向导询问是否开机自动启动 EasyClass 后台服务（首次安装为是 / 否单选、默认「是」；覆盖安装 / 升级为按现状预选的复选框；静默安装按默认「是」写入）。登记在 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 的 `EasyClassDesktop` 值，启动命令为 `EasyClassLauncher.exe --daemon`（静默后台，不弹主窗口）；卸载时自动清除。主界面左下角的设置按钮可在设置窗口中随时开关。
- **WebView2 多窗口托管**：所有应用界面运行在独立的原生 WebView 窗口中，由 `EasyClassWebview` 统一持有、恢复与会话鉴权；支持窗口持久化重放、LRU 淘汰、登录 / 账号 / 本地名单 / 前缀等模态子窗口。
- **统一账号**：桌面端不保存本地密码，账号来自云端 EasyCore。`EasyCore` 本地服务托管云端会话 Cookie，通过专用 WebSocket 长连接与云端同步登录态，支持 SSO 跳转、子用户登录、设备码登录与退出登录。
- **本地 / 云端双数据源**：工具列表同时展示本地与云端项目并带来源标签；云端不可用时自动降级为仅本地数据；打开不同来源的项目时，前端适配层自动把 API 与 WebSocket 指向对应来源。
- **本地数据核**：由 EasyClassDesktop 自行实现的独立本地数据服务（不依赖云端 EasyCore 业务代码），以单个 SQLite 文件存储，提供本地名单 / 计票 / 任务 / 积分 / 座位表 / 小组包 / 易字数 ONNX 识别与历史，无需登录、离线可用。
- **云端主备自动切换**：主地址（阿里云）连接失败、超时、返回网关异常或明显慢于备用地址时自动切换备用地址（Cloudflare），冷却后自动探测切回；支持并发对冲请求（hedged request）。
- **原生桌面能力**：系统托盘（应用快捷入口、FloDot 子菜单、退出）、Windows 通知、文件 / 文件夹选择对话框、悬浮窗；工具页面通过能力桥按需申请 `notify` / `fileDialog` / `account` / `window` / `localLists` 能力。
- **易点 FloDot**：可自定义的常驻悬浮球，支持拖拽、左右贴边半隐藏、多屏跟随、内部图案颜色自定义（默认白色，适配浅色背景图）、展开菜单双模式编排（简易模式按标准按钮与行列自动拼装；完全自定义模式在真实展开窗里自由摆放按钮与触发区）、按钮快捷操作与展示窗模板（文字 / 图片 / SVG / 随机前缀播报、字体导入、渐变背景等），与常驻进程 `EasyClassWidgets` 一体运行。
- **应用后端（BackendService）**：应用可在 `ec-package.json` 中声明常驻后端进程，由 Launcher 随桌面启动、监管、崩溃重启并随桌面退出。目前易点名的 `RandamerBackend` 提供「立即随机点名」快捷操作。
- **核心进程互监**：Launcher / EasyCore / Widgets 等常驻进程互为守护，任一对端退出或无响应时自动拉起；同时通过退出意图标记与单实例互斥体避免「越清理越拉起」。
- **健壮的安装器**：云端目录解析、多分发源（云端 / HTTP(S) / WebDAV）探测与 fallback、Range 多线程 / 多源并发下载、SHA-256 与大小校验、暂存目录原子切换、快捷方式创建与卸载清理。

---

## 应用一览

### 桌面核心组件

| 组件 | 可执行文件 | 说明 |
| --- | --- | --- |
| 课易应用中心 | `EasyClassLauncher\EasyClassLauncher.exe` | 常驻协调器：应用中心界面、安装 / 卸载任务、窗口托管、应用后端监管 |
| 账户中心 | `EasyCore\EasyCore.exe` | 本地 EasyCore：云端账号会话托管、云端转发、本地名单 / 前缀、端口分配、管理控制台 |
| 窗口服务 | `EasyClassWebview\EasyClassWebview.exe` | WebView2 多窗口持有、会话与能力桥、模态窗口与窗口持久化 |
| 原生组件 | `EasyClassWidgets\EasyClassWidgets.exe` | 系统托盘、通知、文件对话框、悬浮窗，以及内置的 FloDot 悬浮球与展示窗 |
| 包管理器 | `EasyClassPackageManager\EasyClassPackageManager.exe` | 命令行安装 / 卸载 / 分发源探测，由 Launcher 调用或手动执行 |

### 工具应用

| 应用 | ID | 说明 | 分发方式 |
| --- | --- | --- | --- |
| 易点名 Randamer | `Randamer` | 课堂随机点名，支持本地名单、云名单、分组抽选、动画与手机端远程遥控；桌面端额外支持本地上传背景音乐（待机 / 点名两段）与快捷操作后端 | 应用包（随包附带 `backend/RandamerBackend.exe`） |
| 易计票 EasyCounter | `EasyCounter` | 投票计票，多任务管理、实时统计、Excel / 海报导出 | 应用包 |
| 易任务 EasyTasks | `EasyTasks` | 教学任务完成情况统计，无极进度 + 五星评分、总览与多端同步 | 应用包 |
| 易排座 EasySeats | `EasySeats` | 教室座位编排，格局编辑、小组划分、随机排座、职位气泡 | 应用包 |
| 易积分 EasyScore | `EasyScore` | 班级积分管理，加减分自动抵消、按期归档、数据总览 | 应用包 |
| 易字数 EasyTextCounter | `EasyTextCounter` | 手写字数识别，拍照 / 上传后自动框字计数（本地 ONNX 模型推理） | 应用包 |
| 易点 FloDot | `FloDot` | 常驻桌面悬浮球：自定义外观与菜单按钮、展示窗模板、跨应用快捷操作 | **内置**，随桌面安装包预置到 `apps\FloDot\`，不可卸载 |

> 五个工具应用（EasyCounter / EasyTasks / EasySeats / EasyScore / EasyTextCounter）共用同一套桌面壳 `tool_app`；易点名使用独立的 `randamer_app` + `randamer_backend`；易点设置界面使用 `flodot_app`，悬浮球本体运行在 `EasyClassWidgets` 进程内。

---

## 系统架构

### 核心组件职责

| 模块 | 路径 | 职责 |
| --- | --- | --- |
| 共享 SDK | `src/easyclass_sdk/` | 仅依赖标准库的轻量基础库，被核心服务与所有工具引用 |
| 应用中心 | `src/launcher/` | 常驻协调器：HTTP 界面、IPC、安装 / 卸载任务、WebView 会话与窗口请求、应用启动、后端进程监管、账号状态监听 |
| 窗口服务 | `src/webview_service/` | 维护 WebView2 主消息循环与全部子窗口；管理工具会话令牌、期望窗口重放、能力桥、模态父窗口禁用、登录 / 账号 / 本地名单 / 前缀模态窗口 |
| 原生组件 | `src/widgets_service/` | 系统托盘菜单、Windows 通知、文件 / 文件夹对话框、简易悬浮窗；`flodot/` 子包为 FloDot 配置模型、控制器、悬浮球与展示窗渲染 |
| 本地 EasyCore | `src/easycore_local/` | 账号与云端网关：`service.py`（路由与状态）、`cloud_link.py`（云端 app WebSocket）、`localdata.py`（本地数据核进程管理与转发）、`local_lists.py`（旧版本地名单存储与 TXT/Excel 导出）、`prefix_cache.py`（前缀缓存）、`console_bridge.py`（管理控制台本地 / 云端聚合）、`randamer_relay.py`（遥控 WS 中继），`web/` 下为账户页、本地名单页、前缀页与控制台适配脚本 |
| 本地数据核 | `src/localdata_core/` | `EasyCore.exe --local-data-core` 真实入口：桌面端自研独立实现（`store.py` 单文件 SQLite、`lists_api.py` / `counter_api.py` / `tasks_api.py` / `score_api.py` / `seats_api.py` / `groups_api.py` / `textcounter_api.py`、`text_engine.py` ONNX 推理、`sync.py` 名单联动、`realtime.py` WS 广播），数据保存在 `data/local_data/easyclass_local.db` |
| 包管理器 | `src/packagemanager/` | 安装、卸载、分发源测试；输出 JSON Lines 进度事件供 Launcher 转发 |
| 易点名 | `src/randamer_app/` | 易点名桌面壳：标准库 `ThreadingHTTPServer`，静态资源托管、广告拦截式透明代理、`/api/local-music/*` 本地背景音乐管理、适配脚本注入 |
| 易点名后端 | `src/randamer_backend/` | 常驻应用后端：`shortcuts.list` / `rosters.list` / `shortcut.execute`，实现「立即随机点名」（保护池持久化、随机前缀） |
| 易点设置 | `src/flodot_app/` | FloDot 设置窗口的 Flask 服务与前端（`web/`）：配置编辑、背景图编辑器、模板编辑器、资产上传、字体列表、应用 / 快捷操作发现 |
| 工具壳 | `src/tool_app/` | 五个工具共用的桌面壳：`specs.py` 配置表、`server.py` 本地 Flask 服务（静态资源注入、云端 / 本地代理、WebSocket 桥接、桌面上下文与偏好）、`web/desktop.js` 前端适配层 |
| 打包 | `packaging/` | `build.py` 一键构建、`entries/` Nuitka 入口脚本、`installer.iss` Inno Setup 脚本、中文安装界面语言文件 |
| 应用清单 | `tools/*/ec-package.json` | 各工具应用的包清单（见[应用包规范](#应用包规范)） |

### 通信方式与运行时状态

所有本地服务只监听 `127.0.0.1`，端口由系统分配并写入 `%LOCALAPPDATA%\EasyClassDesktop\runtime\<name>.json`（原子写入），其他进程通过读取运行时文件发现端口与鉴权令牌。

| 通道 | 说明 |
| --- | --- |
| TCP JSON-Lines IPC | `easyclass_sdk.ipc`：每行一个 JSON 请求 `{"id","method","params"}`，响应 `{"id","ok","result"|"error"}`。用于 Launcher / Widgets / PackageManager / 应用后端，以及 Webview 的工具连接与管理员连接（`hello` 握手后按 `admin` / `tool` 角色分发） |
| 本地 HTTP | Launcher 应用中心、EasyCore 账户与网关、各工具本地壳、FloDot 设置服务、本地数据核 |
| 本地 WebSocket | Launcher `/ws` 推送 `state` / `task` / `catalog`；EasyCore `/ws` 推送 `user` / `status`；EasyCore `/api/randamer/relay-ws` 供易点名页面接入遥控中继；工具壳桥接云端 `/api/{counter,tasks,score,seat-charts}/ws` 与本地数据核对应的 WebSocket |
| WebView 能力桥 | 每个窗口注入 `window.pywebview.api.ec_call(method, params)`，并封装为 `window.easyclass.call`；能力由窗口描述中的 `capabilities` 白名单控制 |
| 云端接口 | 工具与 EasyCore 通过 `cloud.CloudFailover` 访问主 / 备云端；云端业务请求经本地 EasyCore `/api/cloud/forward` 代发（复用云端会话） |
| 环境变量 | 子进程继承 `EASYCLASS_*` 与 `EASYCORE_*` 变量，便于源码直跑与人工测试隔离 |

**运行时文件一览**（`%LOCALAPPDATA%\EasyClassDesktop\runtime\`）：

| 文件 | 写入方 | 内容 |
| --- | --- | --- |
| `launcher.json` | Launcher | `pid`、IPC `port`、`http_port`、`url`、`version` |
| `easycore.json` | 本地 EasyCore | `pid`、`port`、`version` |
| `localdata.json` | 本地数据核 | `pid`、`port`、`data_dir` |
| `widgets.json` | Widgets | `pid`、`port` |
| `webview.json` | Webview | `pid`、`port`、`admin_token`、`max_instances` |
| `backend_<appid>.json` | 应用后端（如 `backend_randamer.json`） | `pid`、`port`、`app_id` |
| `webview_windows.json` | Webview | 各工具的持久化窗口描述（`persist != false` 的窗口） |
| `cloud_state.json` | SDK `cloud` | 当前活跃云端地址、主地址重试时间（跨进程共享） |
| `cloud_login_base.json` | 本地 EasyCore | 最近一次登录入口使用的云端地址 |
| `shutdown.json` | 退出流程 | 全局退出意图标记（30 秒有效期） |
| `<name>.ensure.lock` | SDK `process` | 跨进程串行化服务拉起的文件锁 |

### 关键流程

#### 1. 启动与进程守护

1. 用户启动 `EasyClassLauncher.exe`（安装器创建的开始菜单 / 桌面快捷方式），或由开机自启动的 `EasyClassLauncher.exe --daemon` 静默拉起。`SingleInstance` 互斥体保证只运行一个实例；重复启动会转发 `launcher.show` 并退出。新会话启动时清除上次遗留的退出意图。`--daemon` 不主动显示主窗口，但后台链（Launcher / EasyCore / Widgets）完整常驻。
2. Launcher 依次拉起 `EasyCore`（账号与端口分配）与 `EasyClassWidgets`（托盘 / 原生能力），随后启动自己的本地 HTTP 服务（优先绑定 EasyCore 分配的端口，失败则回退随机端口）、IPC 服务，并启动 `supervision` 互监线程。
3. Launcher 建立到 Webview 的工具会话（`WebviewSession`），通过它创建主窗口加载应用中心页面；Webview 由 Launcher 按需确保运行。
4. 后台线程持续巡检：本地应用目录变化、账号变化（每 2 秒）、应用后端进程健康（每 1.5 秒，指数退避重启）。
5. 三个常驻核心进程 `launcher` / `easycore` / `widgets` 互为守护（`easycore` 额外负责按需常驻的 `localdata`）：每 1.5 秒检查对端健康，发现退出或连续无响应则调用 `ensure_service` 拉起；若处于退出流程则暂停巡检。
6. `ensure_service` 通过进程内锁 + 跨进程文件锁串行化拉起；若旧进程存活但健康检查失败，会强制结束并重启；对运行时文件与进程 PID 双向校验。

#### 2. 账号与云端连接

- 本地 EasyCore 只保存云端登录后获得的会话凭证（device token 或会话 Cookie，SQLite 设置表），并把最近一次同步的云端用户信息落盘缓存；通过 `CloudLink` 与云端 `/api/desktop/ws` 保持专用 WebSocket 长连接：20 秒应用级心跳，云端主动推送用户信息与登录态变化，离线期间业务请求排队等待重连。
- 离线登录态：云端不可达或请求超时/失败时，本地账号接口返回最近一次同步并落盘的账号（标注 `cloud_connected: false`），不会把已登录账号改写成游客/未登录；已有本地账号缓存时，云端登录态刷新改为后台异步（成功 30 秒、失败 15 秒冷却），不阻塞界面请求。只有云端明确返回游客、明确拒绝凭证（401/403）、长连接判定会话失效或用户主动登出时，才清理登录态并切回游客。
- 登录方式：
  - **浏览器 SSO**：`/api/cloud/login` 生成云端授权地址，Webview 打开登录窗口；`rewrite_cloud_login_navigation` 在导航阶段把 SSO 的 `redirect_uri` 固定为主域名，并把主站 `/easycore/callback` 回跳改写为备用域名，避免主站超时导致登录卡住。回调由本地 EasyCore `/api/cloud/auth/callback` 完成换取会话。
  - **子用户登录**：`POST /api/cloud/login/subuser`，用户名 + 密码转发云端。
  - **设备码登录**：`POST /api/cloud/login/device/code` 获取 6 位验证码，`POST /api/cloud/login/device/poll` 轮询结果。
- 云端转发：`POST /api/cloud/forward` 接收 `{method, path, query, headers, body_b64}`，校验路径必须以 `/api/` 开头且禁止 `/api/cloud/*`、`/api/desktop*` 与路径穿越，再经主备云端转发并返回 Base64 响应。
- 主备切换：`CloudFailover.run` 按顺序重试；`run_hedged` 先请求首选地址，1.5 秒未完成则并发请求备用地址，先成功者生效；主地址故障后 60 秒冷却再探测切回，明显慢于备用地址时也会主动切换。状态落盘到 `cloud_state.json` 供全部进程共享。

#### 3. 应用启动链路

以易点名 / 工具应用为例（`randamer_app/__main__.py`、`tool_app/__main__.py`、`flodot_app/__main__.py` 结构一致）：

1. 单实例守卫（互斥体名按应用区分）。
2. `process.ensure_launcher()` 确保 Launcher 常驻，并向其申请 Webview 会话令牌（`webview.session` → Launcher 确保 Webview 运行 → 管理员连接 `session.create`）。
3. 向本地 EasyCore 申请端口（`POST /api/ports/allocate`），启动应用自己的本地 HTTP 壳服务，并注册为工具（`/api/tools/register`）。
4. 通过 `WebviewSession` 创建 `main` 窗口指向本地壳地址，声明窗口能力；断线后自动重新申请会话重连并重放窗口描述。
5. 收到 `window.closed` / `window.evicted` / `session.revoked` 事件后退出，注销工具并关闭本地服务。

**本地或云端双数据源**：工具页面加载时被注入 `window.__EASYCLASS_DESKTOP__`、`__EASYCLASS_TOOL_ID__`、`__EASYCLASS_CLOUD_BASE__` 等变量以及 `/__desktop/desktop.js` 适配脚本。适配层同时保留本地与云端两套 API 前缀：

| 前缀 | 去向 |
| --- | --- |
| `/easycore/api/*`（除账号接口） | 经本地壳 → 本地 EasyCore `/api/cloud/forward` → 云端 EasyCore |
| `/local-api/*` | 经本地壳 → 本地 EasyCore `/api/localdata/forward` → 本地数据核（按需拉起） |
| `/easycore/api/user/info`、`/api/desktop/*`、`/api/local-lists*` | 本地壳直接处理或转发本地 EasyCore |
| `/api/local-music/*`（易点名） | `randamer_app` 本地处理，文件存放于 `data/randamer/music` |

工具页面列表同时显示本地与云端项目并打上来源徽标；`desktop.js` 提供 `setActiveSource`、`fetchSource`、`getUnifiedLists` 等接口，让工具原有代码无需区分来源即可切换数据后端；云端探测失败时自动只展示本地数据。

#### 4. 本地数据核

- 由本地 EasyCore 按需拉起（`/api/localdata/ensure` 或首次 `/api/localdata/forward`），入口为 `EasyCore.exe --local-data-core`，与云端 EasyCore 共享同一个可执行文件（按 `--local-data-core` 分发到 `src/localdata_core`）。
- 本地数据核是桌面端自研的独立实现（不导入服务器 `app` 包）：初始化 `<data-dir>/easyclass_local.db`（单文件 SQLite）→ 预热易字数 ONNX 模型 → 启动多线程 Werkzeug HTTP/WS 服务（Flask + flask-sock）→ 写 `runtime/localdata.json`。
- 提供名单 / 易计票 / 易任务 / 易积分 / 易排座 / 小组 / 易字数七类 API 与 WebSocket（`/api/{counter,tasks,score,seat-charts}/ws`），路径与云端 API 契约保持一致，所有 `/api/*` 响应禁止缓存。
- 名单内容变更时（`POST /api/lists/<id>/items`、合并、删除）自动联动绑定方：计票票数与任务进度按姓名保留，积分表按名单对齐学生，座位表 / 小组包随名单合并或删除。
- 旧版 `easycore_local` 本地名单接口（`/api/local-lists*`）由 `localdata.py` 适配到本地数据核的 `/api/lists`，并兼容迁移旧版 `local_lists` 表数据；仍支持 TXT / Excel 导出。
- 前端可选「本地 / 云端」数据源偏好，按应用或全局保存于本地 EasyCore 设置表（`/api/app-prefs/<app_id>`）。

#### 5. 应用中心、安装与卸载

- 应用中心（`src/launcher/web/index.html`）轮询 `/api/launcher/state` 并订阅 `/ws`，展示：账号卡片（离线时保留账号名并标注「离线」）、已安装应用网格（启动 / 卸载 / 发现新版本时显示「更新」按钮）、安装与更新任务进度、打开「安装组件」窗口；左下角齿轮按钮打开设置窗口。
- 设置页（`/settings` → `settings.html`，由 Launcher 以独立窗口 `settings` 打开，单实例、不持久化）提供两个开关：
  - 「开机自动启动」：`GET /api/launcher/settings/autostart` 读取状态，`POST` 传入 `{enabled}` 立即写入或删除 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 的 `EasyClassDesktop` 值（数据为 `"<当前 EasyClassLauncher.exe>" --daemon`）。仅当 Run 值存在且指向当前运行目录时判定为开启（与安装器判定一致）；源码直跑（未打包）时开关禁用并提示仅安装版可用；关闭开关不结束当前正在运行的后台服务。
  - 「自动更新组件」：`GET / POST /api/launcher/settings/auto_update`（`{enabled}`），持久化到 `config.json` 的 `auto_update`（默认关闭）。开启后 Launcher 启动 5 秒后自动检查云端目录，并每 30 分钟巡检一次（目录拉取失败 5 分钟后重试）；发现已安装组件有新版本且当前无其它任务时依次执行更新，完成后发送桌面通知。
- 安装页（`/install` → `install.html`）拉取云端应用目录（`{cloud_base}/api/packages`，带 15 秒缓存，主备对冲），展示可安装 / 可升级应用（已安装组件有新版本时显示「可更新」徽标与「更新」按钮，同时保留「重新安装」），发起安装 / 更新 / 卸载。
- Launcher 按已安装组件清单版本与云端目录版本比较（`_version_key` 逐段数值比较），结果写入 `/api/launcher/state` 的 `updates` 字段并通过 `state` 事件广播。
- 更新任务（`mode: "update"`，`POST /api/launcher/update` `{package_id}`）复用安装器的差异解压与原子替换流程：开始前暂停该组件的后端巡检、结束其应用进程与后端进程、通知 Webview 关闭该组件的窗口，避免待替换文件被占用；更新成功后恢复后端巡检（新版本后端自动拉起）；内置组件（如 FloDot）随客户端更新，不参与云端更新。
- Launcher 同一时刻只允许一个安装 / 更新 / 卸载任务，启动 `EasyClassPackageManager <mode> --package-id <id> --install-root <apps_dir>`（安装与更新时附带 `--catalog-url`，更新传入 `install` 子命令以复用差异覆盖流程），逐行解析其 stdout JSON 事件（`progress` / `done` / `error`）并广播；取消任务会结束 PackageManager 并清理暂存目录与回滚点。
- 安装器（`packagemanager/installer.py`）：
  - 解析目录并读取包元数据（含 `distributions` 分发源列表）；
  - 内置最高优先级 WebDAV 分发源：`https://drive.zhrhello.top/dav/<包ID>/package.zip`（Basic Auth，用户名 / 密码均为 `EasyClassDownloads`），始终先于 metadata 声明的分发源尝试，失败后自动回退云端等其它分发源；
  - 探测各上游可用性、Range 支持与速度，多源 / 多线程（4 线程，≥1MB 才启用）分片下载，按顺序 fallback；
  - 校验大小与 SHA-256，校验 zip 内 `ec-package.json` 的 `id` 与安全路径；
  - 解压到 `apps/.staging-<id>-<pid>`，按清单差异写入，再整体替换为 `apps/<id>`（旧目录保留为 `.old-<id>-<pid>` 后清理）；
  - 按清单创建桌面与开始菜单快捷方式（`EASYCLASS_NO_SHORTCUTS=1` 或人工测试模式跳过）；
  - 卸载时删除应用目录并移除快捷方式，同步清理该应用的后端进程与运行时文件。
- 内置应用（`builtin: true`，当前为 FloDot）在安装包组装阶段直接放入 `install/apps/FloDot/`，不出现在云端安装流程中，也不可卸载。

#### 6. 应用后端（BackendService）与 FloDot

- `ec-package.json` 的 `backend` 字段声明后端入口（相对应用安装目录）。Launcher 启动后随桌面拉起所有已安装应用的后端：写入 `runtime/backend_<appid>.json`，通过 IPC `ping` 健康检查，崩溃或挂死时按指数退避重启（最长 30 秒），应用卸载后自动清理。
- `RandamerBackend` 通过本地 EasyCore 访问本地名单（`/api/local-lists*`）、云端名单（`/api/cloud/forward`）与随机前缀（`/api/local-prefixes/broadcast`，回退链：云端个人 → 云端默认 → EasyCore 缓存 → 内置兜底），保护池（最近已抽学生）按按钮实例持久化在 `data/randamer_backend/state.json`。
- FloDot 的配置权威在 `EasyClassWidgets` 进程：配置持久化到 `data/flodot/config.json`，资产（背景图、图片、SVG、字体）存放在 `data/flodot/assets/`。`flodot_app` 提供设置页并通过 Widgets IPC（`flodot.get_config` / `flodot.apply_config` / `flodot.preview_reveal` / `flodot.list_fonts` / `flodot.get_screen_info`）读写配置与预览，通过 Launcher 获取应用列表、图标、快捷操作定义并调用应用后端。
- FloDot 菜单编排（schema 2）：`menu.mode` 为 `simple` 或 `custom`；窗口宽高、标准按钮尺寸、按钮触发区一律以相对 1920×1080 基准画布的比例保存，运行时按球所在屏幕可用区 `min(宽/1920, 高/1080)` 统一缩放，超过当前屏可用区 90% 时整体等比缩小；圆角为窗口短边比例（0–50%）。简易模式由 `menu.simple`（rows / cols / button_width / button_height）派生等尺寸网格；完全自定义模式由 `menu.custom`（width / height）与每个按钮的 `rect{x,y,w,h}`（相对窗口比例，缺省即未放置）组成，已放置触发区必须位于窗口内且互不相交。按钮内图标与文字按字号 12→8px（基准）阶梯适配：先换行再缩字号（图标等比），最小字号仍放不下视为非法；旧版像素菜单配置在首次加载时按球所在屏折算迁移为简易模式。
- FloDot 悬浮球、展开菜单、展示窗全部由 PySide6 在 Widgets 进程内绘制：拖拽、左右贴边半隐藏、点击展开 / 收起、离开 1.5 秒自动收起、点击外部收起、多屏跟随、右键菜单；展示窗支持模板库（内置「默认模板」+ 新建 / 复制 / 重命名 / 删除）、元素拖拽缩放旋转吸附、渐变 / 图片背景、字体导入与随机前缀播报，约 3 秒或点击关闭。

#### 7. 优雅退出

托盘「退出 EasyClass」或 Launcher IPC `shutdown` 触发统一清理：

1. 写入 `shutdown.json` 退出意图，停止互监线程（防止清理期间被对端拉起），停止 Launcher 后台巡检与 Webview 会话。
2. 结束进行中的安装任务 → 结束 `apps/` 下所有已安装应用进程（含应用后端）。
3. 依次通知 Webview 退出、Widgets 退出、结束本地数据核与 EasyCore 进程，并在 3 秒窗口内兜底扫描残留运行时进程。
4. 删除 `runtime/` 下各服务与后端运行时文件，清除退出意图标记，`os._exit(0)`。

---

## 数据目录、配置与环境变量

### 数据目录

默认数据根目录为 `%LOCALAPPDATA%\EasyClassDesktop`（可用 `EASYCLASS_DATA_DIR` 覆盖）。

| 路径 | 说明 |
| --- | --- |
| `config.json` | 用户配置（云端地址、WebView 窗口上限等） |
| `runtime/` | 各服务运行时文件、锁文件、窗口持久化描述、云端活跃状态 |
| `logs/` | 轮转日志（`<service>.log`，单文件 2MB，保留 3 份） |
| `data/webview_profile/` | WebView2 用户数据目录（Cookie、缓存、本地存储） |
| `data/local_data/` | 本地数据核的数据目录（`easyclass_local.db` 单文件 SQLite） |
| `data/flodot/` | FloDot 配置 `config.json` 与资产 `assets/`（图片、字体、背景音乐等） |
| `data/randamer/music/` | 易点名用户上传的本地背景音乐（`idle` 待机、`draw` 点名两段）与 `library.json` |
| `data/randamer_backend/state.json` | 易点名后端保护池等状态 |
| 本地 EasyCore 数据库 | 云端会话 Cookie、本地名单（`local_lists`）、前缀缓存、应用偏好等设置 |

默认安装目录为 `%LOCALAPPDATA%\Programs\EasyClassDesktop`（可用 `EASYCLASS_INSTALL_DIR` 覆盖），其中：

```
<安装目录>/
├── EasyClassLauncher/      # 核心应用（各含 exe 与依赖）
├── EasyCore/
├── EasyClassWebview/
├── EasyClassWidgets/
├── EasyClassPackageManager/
└── apps/                   # 已安装 / 内置应用（每个应用一个目录，含 ec-package.json）
    └── FloDot/             # 内置应用
```

### `config.json`

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `cloud_base` | `https://easyclass.zhrhello.top/easycore` | 云端主地址 |
| `cloud_backup_base` | `https://easyclass-cf.zhrhello.top/easycore` | 云端备用地址（主地址失败 / 过慢时启用） |
| `webview_max_instances` | `0` | WebView 窗口数量上限，`0` 表示不限制（超出时按 LRU 淘汰） |
| `auto_update` | `false` | 是否自动更新已安装的云端组件（设置页「自动更新组件」开关） |

### 环境变量

| 变量 | 作用 |
| --- | --- |
| `EASYCLASS_DATA_DIR` | 覆盖数据根目录 |
| `EASYCLASS_INSTALL_DIR` | 覆盖安装目录（应用与资源定位） |
| `EASYCLASS_SOURCE_ROOT` | 源码直跑模式：未找到已编译可执行文件时回退到 `<root>/packaging/entries/*.py`，并把 `<root>/src` 加入子进程 `PYTHONPATH` |
| `EASYCLASS_CLOUD_BASE` / `EASYCLASS_CLOUD_BACKUP_BASE` | 覆盖云端主 / 备地址（优先于 `config.json`） |
| `EASYCLASS_WEBVIEW_MAX` | 覆盖 WebView 窗口数量上限 |
| `EASYCLASS_DOWNLOAD_SOURCE` | 安装器指定优先使用的分发源类型（如 `cloud`、`http`、`webdav`） |
| `EASYCLASS_NO_SHORTCUTS` | 设为 `1` 时安装 / 卸载不创建或删除快捷方式 |
| `EASYCLASS_INSTANCE_SUFFIX` | 单实例互斥体名称后缀，用于隔离并行测试实例 |
| `EASYCLASS_HUMAN_TEST` | 人工测试模式：启用 HTTP 动作日志、跳过快捷方式等真机副作用 |
| `EASYCLASS_HUMAN_ACTION_LOG` | 人工测试动作日志文件路径（JSONL） |
| `EASYCLASS_TEST_PID_FILE` / `EASYCLASS_TEST_STDIO_LOG_DIR` | 人工测试：记录派生进程 PID 与各服务标准输出日志 |
| `EASYCORE_UPSTREAM_DIR` | 兼容保留（本地数据核为自研实现，不再加载上游 `app` 源码） |
| `EASYCORE_MODELS_DIR` | 本地数据核：模型目录（易字数 `textcounter/model.onnx`） |
| `EASYCORE_LOCAL_MODE` 等 | 旧版兼容环境变量，本地数据核不再读取 |

---

## 应用包规范

每个可分发应用在 `tools/<name>/ec-package.json` 中声明清单，构建时写入 `package.zip` 根目录，安装后位于 `apps/<id>/ec-package.json`。

```json
{
  "schema": 1,
  "id": "Randamer",
  "name": "易点名",
  "version": "1.0.0",
  "description": "免费好用的课堂随机点名工具，支持本地名单、云名单、分组抽选与手机端远程控制。",
  "publisher": "EasyClass",
  "entry": "Randamer.exe",
  "backend": "backend/RandamerBackend.exe",
  "icon": "logo.png",
  "shortcut_icon": "logo.ico",
  "shortcut_name": "易点名",
  "capabilities": ["notify", "fileDialog", "account", "window", "localLists"],
  "min_core_version": "1.0.0"
}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `schema` | 是 | 清单格式版本，当前为 `1` |
| `id` | 是 | 应用唯一标识（与安装目录名一致） |
| `name` / `description` / `publisher` / `version` | 是 | 应用中心展示信息 |
| `entry` | 是 | 主程序相对路径（安装目录内） |
| `backend` | 否 | 常驻应用后端入口相对路径，由 Launcher 拉起并监管 |
| `icon` / `shortcut_icon` / `shortcut_name` | 否 | 应用中心图标、快捷方式图标与名称 |
| `capabilities` | 否 | 默认能力示意；实际窗口能力由创建窗口时的 `capabilities` 决定 |
| `builtin` | 否 | `true` 表示随安装包预置的内置应用（不可卸载、不参与云端安装） |
| `min_core_version` | 否 | 要求的最低桌面核心版本 |

构建时 `packaging/build.py` 会在包目录额外生成 `metadata.json`：在清单基础上追加 `icon` / `logo` / `filename` / `sha256` / `size` 与 `distributions` 分发源列表（云端 `/api/packages/<id>/download`，并可合并 `tools/<name>/distributions.json` 中的额外 HTTP(S) / WebDAV 源）。桌面端安装器还会在 `distributions` 之前固定插入内置 WebDAV 分发源（`https://drive.zhrhello.top/dav/<id>/package.zip`，Basic Auth 用户名 / 密码均为 `EasyClassDownloads`），作为最高优先级下载方式。

---

## 开发指南

### 前置条件

- Windows 10/11 x64
- Python 3.13（x64）
- 系统已安装 WebView2 Runtime（Windows 11 自带；Windows 10 通常随 Edge 安装）
- 构建安装包需 [Inno Setup 6 或 7](https://jrsoftware.org/isinfo.php)（CI 未找到时会自动通过 Chocolatey 安装）
- 若要编译安装包：Nuitka + MSVC（`--msvc=latest`，需 Visual Studio Build Tools）

### 仓库布局（源码直跑与构建都需要）

`EasyClassDesktop` 是独立仓库，但运行与构建依赖同级的上游 [EasyClass](https://github.com/Hespruina/EasyClass) 源码目录。典型布局：

```
<workspace>/
├── EasyClassDesktop/      # 本仓库
├── EasyCore/              # 上游 EasyCore：public/console.html（控制台页面）、models/textcounter/model.onnx（易字数模型）
├── randamer/              # 易点名前端静态资源
├── easycounter/           # 易计票前端（+ 图标）
├── easytasks/             # 易任务前端
├── easyseats/             # 易排座前端
├── easyscore/             # 易积分前端
├── easytextcounter/       # 易字数前端
└── assets/                # EasyCounter 静态资源
```

缺少上游目录时：`Tool app` 无法找到静态资源，管理控制台缺少 `console.html`，构建 EasyCore 会因缺少模型或控制台页面而失败。CI 通过检出上游仓库并移动对应目录来准备这些同级源码。

### 安装依赖

```powershell
python -m pip install --upgrade pip
# 运行时与打包（与 CI 一致）
python -m pip install nuitka ordered-set zstandard "flask>=3.0" flask-sock "simple-websocket>=1.0" requests websockets pywebview PySide6
# 本地数据核（自研实现）与本地 EasyCore 所需依赖（按 Python 3.13 / Windows 预编译 wheel）
python -m pip install "gevent>=24.10.2" "greenlet>=3.1.1" "pypinyin>=0.50" "PyYAML>=6.0.2" "zhdate" "tzdata" "numpy>=1.26" "Pillow>=10.0" "onnxruntime>=1.20"
```

> 不要整份安装上游 `EasyCore/requirements.txt`：其中 `greenlet==3.0.1` 不支持 Python 3.13，会触发旧版 gevent 源码编译失败。易字数模型 `model.onnx` 需放在 `../EasyCore/models/textcounter/`（CI 从 Hugging Face 下载）；本地数据核不再依赖上游 `app` 源码。

### 源码直跑

任一服务或应用都可以直接用 Python 从入口脚本启动，便于调试：

```powershell
$env:PYTHONPATH = "D:\Dev\EasyClass\EasyClassDesktop\src"
$env:EASYCLASS_SOURCE_ROOT = "D:\Dev\EasyClass\EasyClassDesktop"   # 让 SDK 在没有编译产物时回退到源码入口
python D:\Dev\EasyClass\EasyClassDesktop\packaging\entries\EasyClassLauncher.py
```

- `EASYCLASS_SOURCE_ROOT` 生效后，`paths.service_command` 找不到已安装的 exe 时会改用 `python packaging/entries/<Name>.py`；启动已安装应用时也会回退到对应入口脚本。
- 如需使用独立的数据 / 运行时目录，设置 `EASYCLASS_DATA_DIR`（及可选 `EASYCLASS_INSTALL_DIR`）。
- 本地数据核在源码模式下通过 `--models-dir`、`EASYCORE_MODELS_DIR` 或同级 `../EasyCore/models` 找到易字数模型目录（不再需要上游 `app` 包）。

### 人工测试

`test/human-test.py` 是源码直跑的人工测试启动器，连接真实云端 EasyCore（不 mock）：

```powershell
python test\human-test.py
```

- 使用隔离的模拟安装目录 `test/testing-env/`（`apps/`、`data/`），测试前自动备份旧环境、结束时还原；
- 数据目录、实例互斥体后缀、路由等均与正式环境隔离；跳过桌面 / 开始菜单快捷方式；
- 预置 `builtin` 内置应用到模拟安装目录，安装、启动、卸载应用均走真实流程；
- 在终端按 `Ctrl+C` 结束测试，自动关闭全部派生进程并收集日志；
- 每次运行的日志位于 `test/testing-logs/<run-id>/`：`harness.log`、`human-actions.log`、`components/`（各组件日志）、`stdio/`（标准输出）、`summary.json`、`pids.log`、`testing-env-layout.txt`。

---

## 构建与发布

### 构建脚本 `packaging/build.py`

```powershell
python packaging/build.py                                # 构建全部应用 + 工具应用包 + 组装安装目录 + 安装器
python packaging/build.py --only EasyCore,EasyClassLauncher   # 仅构建指定目标
python packaging/build.py --skip-build                   # 仅组装安装目录 / 应用包 / 安装器（使用已有 dist）
python packaging/build.py --skip-installer               # 构建但不生成安装器
python packaging/build.py --skip-assemble                # 仅编译，不组装
```

可选环境变量：

| 变量 | 说明 |
| --- | --- |
| `NUITKA_JOBS` | Nuitka C 编译并行数（CI 使用 `4`） |
| `NUITKA_LTO` | `yes` 开启链接时优化（产物更小、链接更慢）；默认 `no` |
| `CLCACHE_DIR` | MSVC 内联 clcache 缓存目录，默认 `build/clcache` |
| `ISCC_PATH` | 显式指定 Inno Setup 编译器路径 |

构建目标（13 个 Nuitka standalone 目标）：

| 目标 | 源码模块 | 说明 |
| --- | --- | --- |
| `EasyCore` | `easycore_local` + `localdata_core` | 同时作为本地数据核入口（`--local-data-core`）；附带 `web/`、`models/`、上游 `console.html` |
| `EasyClassLauncher` | `launcher` | 附带 `web/` |
| `EasyClassWebview` | `webview_service` | |
| `EasyClassWidgets` | `widgets_service` | 启用 PySide6 插件 |
| `EasyClassPackageManager` | `packagemanager` | 保留控制台（CLI） |
| `Randamer` | `randamer_app` | 附带上游 `randamer/` 静态资源与图标 |
| `RandamerBackend` | `randamer_backend` | 打包 Randamer 时并入 `backend/` 子目录 |
| `FloDot` | `flodot_app` | 设置界面；作为内置应用放入 `install/apps/FloDot/` |
| `EasyCounter` | `tool_app` | 附带 `easycounter/`、`assets/`、`tool_app/web/` |
| `EasyTasks` | `tool_app` | 附带 `easytasks/`、`tool_app/web/` |
| `EasySeats` | `tool_app` | 附带 `easyseats/`、`tool_app/web/` |
| `EasyScore` | `tool_app` | 附带 `easyscore/`、`tool_app/web/` |
| `EasyTextCounter` | `tool_app` | 附带 `easytextcounter/`、`tool_app/web/` |

### 构建产物

| 产物 | 路径 | 说明 |
| --- | --- | --- |
| Nuitka 产物 | `build/nuitka/<App>.dist/` | 每个应用一个独立目录 |
| 安装目录 | `dist/install/` | 核心组件目录 + `apps/FloDot/` |
| 工具应用包 | `dist/packages/<id>/` | `package.zip`、`metadata.json`、`logo.png`；同时复制到 `../EasyCore/packages/<id>/` 供云端分发 |
| 安装程序 | `dist/EasyClassDesktop-Setup-<version>.exe` | Inno Setup 输出；默认安装到 `%LOCALAPPDATA%\Programs\EasyClassDesktop`，无需管理员权限 |

版本号唯一来源为 `src/easyclass_sdk/__init__.py` 的 `__version__`，`build.py` 读取后通过 `/DMyAppVersion=<版本>` 注入 `installer.iss`。

构建前 `build.py` 会执行契约校验：`installer.iss` 的 `[UninstallRun]` taskkill 进程清单必须与 `updater/workflow.py` 的 `PROCESS_NAMES` 一致；`UpdaterExit*` 退出码常量必须与 `updater/__init__.py` 一致；默认安装目录、数据根与迁移子目录名必须符合 `easyclass_sdk/paths.py` 的约定且安装目录与数据根不同名同路径；`AppId` 必须与 `layout.APP_ID` 一致。不一致直接终止构建。

安装脚本要点：仅简体中文界面；可选创建桌面快捷方式；自定义「开机自动启动」询问页位于「附加任务」页之前——首次安装（无卸载注册项）显示是 / 否单选并默认「是」，覆盖安装 / 升级显示复选框并按 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 的 `EasyClassDesktop` 值是否指向当前安装目录预选，静默安装按默认「是」写入，安装收尾阶段写入或删除该值，卸载时清除；卸载时先用 `taskkill /T /F` 结束各核心进程、应用进程与应用后端进程（含 `EasyClassPackageManager.exe`、`RandamerBackend.exe`），随后通过 `[UninstallDelete]` 整目录删除 `{app}`（含 `apps\` 下后续安装的应用与运行时产物，避免卸载残留；安全性由安装前目录规整保证：`NormalizeInstallDir` 会把用户手输或 `/DIR=` 指定的非独立目录自动补成 `EasyClassDesktop` 子目录）；旧版装在盘符根目录、安装目录末级不是 `EasyClassDesktop`，或混有任何不属于 EasyClass 的文件 / 文件夹时，`EasyClassUpdater layout` 会弹窗警告并建议迁移到 `<安装目录>\EasyClassDesktop`（先复制自有内容，再同步更新注册表、快捷方式与开机自启动，最后清理旧位置的 EasyClass 内容；迁移可重试续传；并通知安装器本次及后续更新均装入该子目录；选择暂不修复则以退出码 42 终止本次安装）；安装目录与卸载注册信息位于当前用户下（`PrivilegesRequired=lowest`、`x64compatible`）。用户数据目录 `%LOCALAPPDATA%\EasyClassDesktop` 不随卸载删除。

### 持续集成（GitHub Actions）

工作流 `.github/workflows/build-installer.yml` 在每次 `push` 与手动 `workflow_dispatch` 时运行：

1. **build（矩阵，最多 6 并发）**：对 13 个应用逐一处理
   - 检出本仓库与上游 `EasyClass`，按应用准备同级源码目录；`EasyCore` 额外从 Hugging Face 下载易字数模型；
   - 安装 Python 3.13 与依赖；`python -m compileall -q src packaging` 做语法校验；
   - 计算源码哈希（按应用精确取输入：入口脚本、该应用实际使用的 `src/` 模块目录（含 `localdata_core`）、共享 SDK（含 `__version__`）、`build.py`、该应用嵌入的资源与图标、该应用使用的上游 EasyClass 目录/文件，以及 `NUITKA_LTO`），据此恢复 `dist` 缓存：命中即完全跳过 Nuitka 编译；`workflow` 文件、其它应用的子包清单与不相关的上游目录不参与哈希，上游 EasyClass 主仓库的对应目录变化只使依赖它的应用哈希失配并重编；
   - 恢复 clcache 中间产物缓存（`restore-keys` 跨提交复用）；未命中时执行 `python packaging/build.py --only <App> --skip-installer`；
   - 上传 `<App>-dist` artifact（保留 1 天）。
2. **assemble**：下载全部 dist artifact → 执行 `python packaging/build.py --skip-build` 组装安装目录、生成应用包并调用 Inno Setup → 将 `dist/packages` 压缩为 `packages.zip` → 上传安装程序与 `packages.zip` artifact（保留 14 天）。
3. **release（发布模式：手动触发，或默认分支 `__version__` 变化）**：读取 `__version__` 作为标签 `v<version>`，创建或更新 GitHub Release，仅上传 `EasyClassDesktop-Setup-<version>.exe`（子包不再作为 Release 资产上传，既有 Release 中的旧资产不做处理）。
4. **publish-webdav（WebDAV 分发，非强制，与 `release` 并行）**：`needs: [meta, assemble]`，job 级 `continue-on-error`，失败不拖垮整体运行。
   - 触发：发布模式，或默认分支上任一子包清单（`tools/*/ec-package.json`，排除 `builtin: true` 的 FloDot）的 `version` 相对 push 前发生变化；
   - 上传：发布模式上传安装包至 `<base>/EasyClassDesktop-Setup-<version>.exe` 与全部子包目录；仅子包变化时只上传变化的子包目录，不发布 Release；远程布局为 `<base>/<包ID>/{package.zip, metadata.json, logo.png}`；
   - 脚本 `packaging/publish_webdav.sh`（bash + curl）：全部请求强制 HTTP/1.1（`--http1.1`），规避大文件 PUT 在 HTTP/2 下被服务端或中间设备异常断流（`curl: (92) HTTP/2 stream was not closed cleanly: PROTOCOL_ERROR`）；请求带自定义 UA `EasyClassDesktop-CI/1.0`（可用 `EASYCLASS_WEBDAV_USER_AGENT` 覆盖），便于服务端/WAF 按 UA 放行 CI；MKCOL 目标目录（405 视为已存在），每文件最多 8 次尝试，指数退避封顶 60s 加 0–2s 抖动，仅对 `000/408/423/425/429/5xx` 重试，`401/403/404` 等显式 4xx 立即失败（首次失败输出响应头与响应体前 400 字符便于定位）；PUT 接受 200/201/204 后 HEAD 校验 `Content-Length`，单文件失败不中断其余上传，末尾汇总失败并 exit 1；
   - 凭据通过仓库 Secrets 提供：`EASYCLASS_WEBDAV_INSTALLER_USER` / `EASYCLASS_WEBDAV_INSTALLER_PASSWORD`（安装包账号）、`EASYCLASS_WEBDAV_PACKAGES_USER` / `EASYCLASS_WEBDAV_PACKAGES_PASSWORD`（子包账号）；地址默认 `https://drive.zhrhello.top/dav`；
   - 同一 job 末尾执行 `Push packages to EasyCore` 步骤（`if: !cancelled()`，与 WebDAV 相互独立）：脚本 `packaging/publish_easycore.sh` 把同一批子包以 multipart 形式 `POST https://easyclass.zhrhello.top/easycore/api/ci/update_packages`（请求头 `X-CI-Key`），由 EasyCore 校验后原子落盘到 `packages/<包ID>/`，即时成为云端下载源；仅子包变化时同样只推送变化的子包；密钥来自仓库 Secret `EASYCLASS_CI_UPDATE_KEY`，须与 EasyCore `config.yml` 的 `ci.update_packages_key` 一致（该值由 EasyCore 首次启动时自动生成 128 字符随机串并写回 config.yml）；
   - LTO：发布模式（手动触发或顶层版本变化）下全部应用 `NUITKA_LTO=yes`；仅子包版本变化时只对本轮变化的子包对应应用置 `yes`（`Randamer` 同时包含随包合并的 `RandamerBackend`），其余应用保持 `no` 并命中各自缓存；两种模式的缓存互不串用。

---

## 测试

- 当前仓库以 `test/human-test.py` 人工端到端测试为主：覆盖启动、登录、应用安装 / 启动 / 卸载、本地数据核、FloDot 设置等真实流程，并收集组件日志、HTTP 动作轨迹与进程树摘要。
- 提交前建议执行与 CI 一致的静态校验：

```powershell
python -m compileall -q src packaging
```

- 调试时可开启 `EASYCLASS_HUMAN_TEST=1` 与 `EASYCLASS_HUMAN_ACTION_LOG=<path>`，本地各 Flask 服务会把人工触发的请求（敏感字段自动脱敏）追加为 JSONL。

---

## 日志与故障排查

| 现象 | 排查建议 |
| --- | --- |
| 启动后没有窗口 | 查看 `%LOCALAPPDATA%\EasyClassDesktop\logs\launcher.log`、`webview_service.log`；确认 `runtime/launcher.json` 存在且 PID 存活；确认系统 WebView2 Runtime 可用 |
| 应用无法启动 | 查看 `logs/` 下对应的 `tool_*.log` / `randamer_app.log` / `flodot_app.log`；检查 `apps/<id>/ec-package.json` 与 `entry` 文件是否存在 |
| 云端功能不可用 | 查看 `easycore_local.log` 与 `runtime/cloud_state.json`；可用 `EASYCLASS_CLOUD_BASE` / `EASYCLASS_CLOUD_BACKUP_BASE` 指向测试云端；确认 `/api/cloud/link` 的 `connected` 状态 |
| 安装失败 | `launcher.log` 中有 PackageManager 的逐行事件与 stderr；可手动运行 `EasyClassPackageManager test-sources --package-id <id>` 检查各分发源可用性与速度 |
| 本地数据缺失 | 本地数据核按需启动，查看 `localdata.json` 与 `logs/localdata.log`；数据位于 `data/local_data/`；`easycore_local.log` 中有拉起与转发日志 |
| 疑似残留进程 | 正常退出请走托盘「退出 EasyClass」或 Launcher IPC `shutdown`；`runtime/` 下文件可用于定位各服务 PID；退出流程包含 3 秒兜底扫描 |

日志位置：`%LOCALAPPDATA%\EasyClassDesktop\logs\<服务>.log`（2MB 轮转 ×3）。敏感字段（`password`、`token`、`session`、`code`、`state`、`secret` 等）在记入人工测试动作日志前会被脱敏。

---

## 安全说明

- 所有本地 HTTP / IPC / WebSocket 服务只绑定 `127.0.0.1`，端口写入仅当前用户可读的 `%LOCALAPPDATA%` 运行时目录。
- Webview 管理员能力需要 `admin_token`（进程启动时随机生成并写入 `runtime/webview.json`）；工具连接需要 Launcher 申请的会话令牌，且 `tool_id` 必须与令牌匹配；页面能力按 `capabilities` 白名单逐项校验。
- 登录凭据仅用于转发云端登录接口，不在本地落盘；本地只保存云端会话 Cookie。
- 云端转发与本地转发接口严格校验路径前缀并拒绝路径穿越与内部管理路径。
- 安装包下载后强制校验大小与 SHA-256，并校验 zip 内清单的 `id` 与成员路径。

---

## 许可证

本项目基于 [GNU General Public License v3.0](LICENSE) 发布。
