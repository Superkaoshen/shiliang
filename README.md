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

初始化脚本会生成管理密码和 API 密钥。默认管理入口为服务器本机 `127.0.0.1:8080`；客户部署步骤见 [服务器部署指南](server-deploy/部署说明.md)，业务系统接口见 [API 调用说明](server-deploy/API调用说明.md)，Codex 部署提示词见 [Codex 部署提示词](server-deploy/Codex部署提示词.md)。

生成客户部署 ZIP：在项目根目录运行 `python build_server_bundle.py`。输出为 `Vectorizer服务器部署包.zip`，只包含服务器运行所需源码、模板、部署文档、API 文档和 Codex 提示词，不包含 `.env`、`data/`、Windows 账号配置或浏览器资料。

### GitHub Actions 构建

[Build server](https://github.com/Superkaoshen/shiliang/actions/workflows/build-server.yml) 在服务器相关代码推送到 `main`、提交 Pull Request 或手动点击 **Run workflow** 时运行：构建 Linux amd64 镜像，在镜像内执行服务器测试，再检查容器健康、管理和远程桌面鉴权、Chromium 启动。

`main` 构建通过后使用仓库自带的 `GITHUB_TOKEN` 发布镜像，无需额外配置构建密钥：

- 最新镜像：`ghcr.io/superkaoshen/shiliang:latest`
- 固定版本：`ghcr.io/superkaoshen/shiliang:sha-<完整提交 SHA>`
- 部署文件：在运行页的 **Artifacts → vectorizer-server-deploy** 下载 ZIP。

Pull Request 只构建和测试，不发布镜像。GHCR 包首次创建后可能为私有；匿名拉取需要包所有者在包设置中将其设为 Public，否则先使用有 `read:packages` 权限的凭据登录 GHCR。

服务器解压部署包进入 `vectorizer-server` 目录，或克隆仓库进入 `server-deploy`，执行：

```bash
bash setup.sh
# 在 .env 中添加此项；已有时修改原有值。
echo 'VECTORIZER_IMAGE=ghcr.io/superkaoshen/shiliang:latest' >> .env
docker compose pull vectorizer
docker compose up -d --no-build
```

后续更新同样执行 `pull` 和 `up -d --no-build`，保留 `.env` 与 `data/`。正式部署可将 `latest` 替换为固定版本标签。构建检查不包含真实账号的图片转换或 OSS 上传。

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
