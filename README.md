# Vectorizer 图片矢量化服务

通过浏览器操作 Vectorizer.ai，提供图片转换 API、账号轮询、故障熔断、任务持久化和可选的阿里云 OSS 结果上传。项目包含 Windows 桌面管理中心和 Linux Docker 服务器版。

实际图片转换需要可用的 Vectorizer.ai 账号、浏览器及网络连接。

## Windows 桌面版

需要 Python 3.12 和 Google Chrome。在项目目录执行：

```powershell
python -m venv ".manager-venv"
& "./.manager-venv/Scripts/python.exe" -m pip install -r "requirements-manager.txt"
& "./.manager-venv/Scripts/python.exe" "desktop_manager.py"
```

在界面中添加账号并配置服务。使用 Cloudflare Tunnel 或构建 EXE 前，按 [Cloudflared 来源记录](manager_bin/cloudflared-source.json) 下载官方 Windows amd64 程序，校验 SHA256 后保存为 `manager_bin/cloudflared.exe`。

构建桌面程序：

```powershell
./build_manager.ps1 -Python "C:/path/to/python.exe"
```

详细功能和使用方法见 [桌面管理中心说明](DESKTOP_GUIDE.md)。

## Linux 服务器版

需要 Docker 和 Docker Compose。克隆后在服务器执行：

```bash
cd "server-deploy"
bash setup.sh
docker compose up -d --build
```

初始化脚本会生成管理密码和 API 密钥。默认管理入口为服务器本机 `127.0.0.1:8080`；访问方式、账号配置、OSS 和 HTTPS 部署见 [服务器部署说明](server-deploy/部署说明.md)。

## 项目结构

| 路径 | 用途 |
|---|---|
| `vectorizer_server.py` | 图片转换、任务队列与业务 API |
| `account_pool.py` | 账号调度、故障熔断与恢复 |
| `desktop_manager.py` / `manager_core.py` | Windows 界面、配置和进程管理 |
| `server-deploy/` | Docker 部署、服务器管理页面和鉴权入口 |
| `tests/` | 桌面核心与业务回归测试 |
| `api_server.py` / `admin_server.py` | 原有转发层和网页管理入口 |

## 测试

```powershell
& "./.manager-venv/Scripts/python.exe" -m unittest discover -s "tests" -v
```

服务器测试需要其依赖环境，见 `server-deploy/requirements.txt` 和 `server-deploy/tests/`。

## 配置与数据

仓库保留源码、测试、部署模板和文档。账号配置、密钥、浏览器登录资料、数据库、日志、虚拟环境及 EXE/ZIP 构建产物由 `.gitignore` 排除，需在部署环境单独准备。配置模板位于 `server-deploy/config.example.ini` 和 `server-deploy/.env.example`。
