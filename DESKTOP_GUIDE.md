# Vectorizer 桌面管理中心

双击本目录的 **Vectorizer管理中心.exe** 即可打开。无需安装 Python，也无需先运行 BAT 或网页管理服务。适用于 Windows 10/11 64 位。

**本次会话已录入的配置**：你在先打开的验证窗口中添加了账号并启动了 API，这份数据在 `.manager-qa` 目录。该目录也提供了同版本的 **Vectorizer管理中心.exe**；从这里打开可沿用刚才的账号及运行进程。切换前关闭旧窗口，选择“否：保留后台运行”，再打开此 exe。项目根目录的 exe 仍读取原有六通道 config.ini，两份配置不会互相覆盖。

## 三步使用

1. **账号管理**：新增账号只需填写邮箱、密码，自动分配 3 个浏览器及独立端口。旧配置中同邮箱的三个通道自动合并显示，无需重复添加。
2. **设置**：确认已安装 Google Chrome。原项目启用了阿里云 OSS，需要填写 Access Key、Secret Key；不使用 OSS 时取消勾选，结果仍可从 `/get_image` 下载。
3. 点击 **一键启动**：依次准备浏览器、启动 API、启动 Cloudflare。等待概览中的 Cloudflare 显示“已连接”，复制公网地址。

首次启动需要等待浏览器登录，可能出现 Chrome 窗口。若网站要求人工验证，在对应浏览器中处理。通道就绪表示处理线程正常，不等同于账号登录或实际图片转换已经验证成功。

账号修改后点击“应用并重启 API”。重启会中断当前任务；业务服务会从 SQLite 恢复未完成任务。为避免重复处理，建议空闲时重启。

## 账号轮询与熔断

- 新任务在有空闲浏览器的可用账号之间轮询，再分配到该账号的空闲浏览器。每账号最多同时处理 3 个任务。
- 登录失败、浏览器故障等在当前恢复尝试耗尽后，熔断整个账号；其 3 个浏览器立即停止领取新任务。正在执行的其他任务允许收尾。
- 失败任务保留原任务编号，转交下一可用账号；至少启用两个不同账号才能实现账号间故障切换。
- 全部账号不可用时，任务留在队列等待。重启会保留熔断状态，不会重新使用故障账号。
- 修复登录或账号问题后，在“账号管理”选中账号并点击“解除所选账号熔断”。无需重启 API，调度会自动恢复。
- 非法图片、下载失败、OSS 上传失败只影响对应任务，不会导致整个账号熔断。

## 图片 URL 支持

默认支持 `oss.huitujiang.com`、`oss.mihuifang.com` 和 `oss-cn-guangzhou.aliyuncs.com`。配置了 `oss.allowed_input_hosts` 时以该列表为准；OSS 公网域名及 Endpoint 也会纳入允许范围。

本次已补充实际使用的 `.manager-qa/config.ini` 白名单，原配置留有备份。`https://oss.huitujiang.com/stream-image/…/*.jpg` 可以通过 `POST /add_task` 的 `input_url` 提交；无需打开 OSS 结果上传选项。已失败的请求需要重新提交。

## Cloudflare

- **临时地址**：默认模式，不需要 Cloudflare 账号。点击启动后自动获得 `https://…trycloudflare.com` 地址；重启可能改变地址，适合试用。
- **固定域名 · Token**：在 Cloudflare 控制台创建隧道，复制 Token 本身到管理器。在控制台将域名的 Service 设置为 `http://127.0.0.1:7090`；填写域名仅用于界面展示，不会替你修改远端配置。
- **固定域名 · 凭据文件**：填写 Tunnel ID、凭据 JSON 路径和域名，也可导入已有 YAML。初次配置可点击“同步 DNS 路由”，该操作需要已存在的 Cloudflare 登录证书。

管理器为隧道生成独立配置，不覆盖用户目录下的 `.cloudflared/config.yml`。原项目附带的 `cloudflared.exe` 是不完整文件（约 8 MB，文件头声明的内容至少约 51 MB），会报 WinError 193“不是有效的 Win32 应用程序”。已备份为 `cloudflared.exe.invalid.bak`，并在项目根目录和 `.manager-qa` 中换成官方 **2026.9.3 Windows amd64** 版本。新管理器 exe 内也包含该官方版本。

Cloudflare 的“已连接”来自其本机 `/ready` 健康检查，表示已连接 Cloudflare 网络。固定域名的 DNS、远端路由是否正确还需实际访问验证。

## 状态、日志和退出

- 运行概览显示 API 存活状态、处理线程就绪情况、账号通道、队列数量、处理中数量、成功/失败数。
- 运行日志可切换业务日志、启动日志、Cloudflare 日志。只读日志末尾，避免数百 MB 日志卡住界面。
- 程序每 5 秒刷新状态；耗时启动操作在后台线程执行。
- 关闭窗口时，可选择“停止后退出”或“保留后台运行”。保留后台后再次打开同目录的管理器，可以继续管理原进程。
- 停止操作只针对该数据目录中由管理器记录并核验的进程，不按进程名批量关闭 Python 或 Cloudflare。
- 如果 7090 由旧 BAT 或其他程序启动的服务占用，管理器只监测其状态。请先关闭原服务窗口，再由管理器启动。
- API 停止时，独立启动的 Chrome 窗口可能保留，便于保留登录会话；需要时可手动关闭。

## 文件与迁移

| 文件 | 用途 |
|---|---|
| Vectorizer管理中心.exe | 主程序，包含 Python、业务依赖和 Cloudflared |
| config.ini | 原有业务配置及账号；保存前生成 `.bak` 备份 |
| manager_settings.json | 桌面设置及 Windows DPAPI 加密的 OSS 密钥、隧道 Token |
| manager_runtime.json | 本目录管理的进程 PID、创建时间及隧道状态来源 |
| manager_logs/ | API 启动日志及每次 Cloudflare 启动日志 |
| vectorizer_app.log | 业务日志；新版本轮转保留，单文件最大约 10 MB，3 个备份 |
| temp/tasks.sqlite3 | 业务任务队列与结果状态；真实位置遵循 config.ini |
| account_health.sqlite3 | 账号熔断状态及任务尝试记录；迁移时与任务数据库一起保留 |
| chrome-data-vectorizer-*/ | 各账号独立的 Chrome 登录资料 |

将 exe 放在一个可写目录使用。单独复制 exe 到新电脑可从空配置开始，但仍需安装 Chrome、添加账号；不会内置现有账号或密钥。迁移原配置时同时复制 config.ini，以及确实需要保留的任务和浏览器资料。Windows 加密密钥与当前用户绑定，换电脑或用户后在设置中重新填写。

账号密码仍按原业务契约明文保存在 config.ini 及备份中。新填写的 OSS 密钥和 Cloudflare Token 使用 DPAPI 保存，不写入系统环境变量，不作为进程命令行参数。

## 原项目分析

| 模块 | 职责与现状 |
|---|---|
| vectorizer_server.py | 主业务服务，7090 端口；Flask API、DrissionPage 驱动 Chrome、账号通道、SQLite 队列、OSS 结果上传 |
| api_server.py | 5000 端口的同步上传转发层；依赖 7090，不是主业务入口，本管理器不启动它 |
| admin_server.py / admin_templates | 7070 端口的旧网页管理页；服务启动写死 D 盘 Python 路径，进程按命令行片段匹配，离线状态标签也有误导 |
| start_service.bat | 旧启动器固定启动六个浏览器，并要求用户环境变量中的 OSS 密钥 |
| desktop_manager.py | 新增桌面界面与打包入口，打开界面不会导入或启动业务服务 |
| manager_core.py | 新增配置校验、原子保存、密钥保护、精确进程管理、API/隧道健康检查 |
| account_pool.py | 按邮箱归组、每账号 3 个浏览器、账号轮询、持久化熔断与手动恢复 |

此项目通过浏览器操作 Vectorizer.ai，并非独立实现图像矢量化算法，因此实际转换受网站页面变化、账号权限、浏览器登录和网络影响。原业务 API 没有应用层鉴权；公网使用的访问控制应在实际部署时配置。

账号仍从 config.ini 读取，兼容原有多通道配置。业务服务已接入账号轮询与熔断，浏览器初始化移至工作线程，并增加输入图片校验、持久化恢复和账号状态显示。旧启动器和旧网页管理器保留，建议日常统一使用新 exe，避免同时启动。

## 开发与构建

职责分离：桌面组件只处理交互，核心模块负责配置和进程；复用原业务服务，不额外引入网页服务器或 UI 框架。只实现当前管理需要，不增加自动更新、开机服务、账号云同步等功能。

使用 Python 3.12 在项目本地虚拟环境构建：

```powershell
./build_manager.ps1 -Python "C:/path/to/python.exe"
```

脚本将依赖安装到 `.manager-venv`，执行测试，再输出单文件 exe。不会提交代码或修改系统环境变量。构建前先关闭本目录的 exe；如保留了后台 API，请先停止，以免 Windows 文件占用阻止覆盖。

Cloudflared 文件位于 `manager_bin/cloudflared.exe`，官方来源和 SHA256 记录在 `manager_bin/cloudflared-source.json`。如重新下载，请使用记录的官方 URL 并校验哈希，不要使用原目录中无法执行的旧文件。

```powershell
./.manager-venv/Scripts/python.exe -m unittest discover -s "tests" -v
./.manager-venv/Scripts/python.exe "desktop_manager.py"
```

回归测试覆盖账号配置、3 浏览器分配、六线程轮询、整账号熔断、任务切换与重启恢复、迟到结果竞争、非法输入和 OSS 故障隔离、图片域名白名单、密钥加密及进程管理。另以模拟浏览器完成两账号、六线程、12 个任务的故障切换验证。模拟验证不等同于真实网站转换，真实转换与固定域名部署仍需有效账号和部署配置完成联调。
