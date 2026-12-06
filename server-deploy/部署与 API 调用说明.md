# Vectorizer 服务器部署与 API 调用

## 部署位置与网络入口

服务器部署目录为 `/www1/vectorizer-server`。Compose 默认只监听服务器本机的 `127.0.0.1:8080`，不会直接开放到公网。

服务器管理页和 API 共用 `8080` 端口。服务器本机上的业务服务可以调用 `http://127.0.0.1:8080`。从自己的电脑管理时，先建立 SSH 转发：

```powershell
ssh -N -L 18080:127.0.0.1:8080 -p 21962 root@23.140.4.211
```

保持 SSH 窗口打开，在本机浏览器访问 `http://127.0.0.1:18080`。管理员用户名默认为 `admin`，初始密码由首次运行 `bash setup.sh` 时生成并显示。管理员密码、API 密钥和其他部署变量保存在服务器的 `/www1/vectorizer-server/.env`，该文件权限为 `600`。

需要从服务器外部提供业务 API 时，应通过 HTTPS 反向代理或 Cloudflare Tunnel 转发到 `vectorizer:8080`（同一 Docker 网络）或服务器本机的 `127.0.0.1:8080`。不要把明文 HTTP 管理页和 API 密钥直接暴露到公网。

## 账号和 Cookie 登录

1. 登录管理页，在“账号管理”中添加或编辑账号。
2. 填入 Vectorizer.ai 提供的 `VK=...` Cookie。Cookie 输入框按密码字段处理，页面不会回显已保存的 Cookie。
3. 保存账号，然后点击“启动 / 恢复接单”。启动后服务把 Cookie 写入该账号的三个独立 Chromium 浏览器，并刷新 Vectorizer.ai 检查登录状态。
4. 如果账号仍显示未登录或熔断，更新 Cookie 后解除熔断并重新启动服务。Cookie 失效、过期或官网要求额外验证时，需要换用有效 Cookie，并在远程浏览器中完成人工验证。

账号 Cookie 以明文保存在服务器 `/www1/vectorizer-server/data/config.ini`，目录只供服务器管理员访问。请像保存密码一样保护它，不要放进代码仓库、命令历史或公开文档。

## API 认证

所有 API 请求都需要 HTTP Header：

```text
Authorization: Bearer <API_KEY>
```

在服务器上读取 API 密钥时可以执行：

```bash
cd /www1/vectorizer-server
grep '^API_KEY=' .env
```

只将密钥配置在可信业务后端。不要放入浏览器前端代码或公开页面。

## 接口

### 查询服务状态

```bash
curl -sS http://127.0.0.1:8080/status \
  -H "Authorization: Bearer $API_KEY"
```

`/status` 返回服务状态、排队和处理中数量、账号熔断状态及工作线程信息。`/healthz` 是不需要密钥的容器存活检查。`/readyz` 需要 API 密钥，可用于检查工作线程和任务数据库是否就绪。

### 上传本地图片

```bash
curl -sS http://127.0.0.1:8080/add_task \
  -H "Authorization: Bearer $API_KEY" \
  -F 'file=@./input.png' \
  -F 'format=svg'
```

`format` 支持 `svg` 或 `eps`。成功时返回 `id` 和 `taskid`。

### 从服务器可访问的图片 URL 创建任务

```bash
curl -sS http://127.0.0.1:8080/add_task \
  -H "Authorization: Bearer $API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"input_url":"https://example.com/input.png","filename":"input.png","format":"svg"}'
```

服务器必须能够访问图片 URL。URL 方式适合业务后端已有对象存储的场景。

### 轮询任务

```bash
curl -sS "http://127.0.0.1:8080/try_get?taskid=$TASK_ID" \
  -H "Authorization: Bearer $API_KEY"
```

`code=1` 表示仍在排队或处理中。`code=0` 表示成功，`code` 为其他值表示失败。请以 JSON 中返回的任务状态和消息处理异常。

### 下载结果

未启用 OSS 时，成功任务可通过 `/get_image` 下载：

```bash
curl -fS "http://127.0.0.1:8080/get_image?taskid=$TASK_ID" \
  -H "Authorization: Bearer $API_KEY" \
  -o ./result.svg
```

启用 OSS 后，成功结果还会返回 `result_url`，业务服务可使用该地址下载结果。签名 URL 到期后失效，业务端应及时保存结果。

## 运维命令

```bash
cd /www1/vectorizer-server
docker compose ps
docker compose logs --tail=100 vectorizer
docker compose restart vectorizer
docker compose stop
docker compose up -d
```

更新代码后先备份 `data/` 和 `.env`，再上传新版本并运行：

```bash
docker compose up -d --build
```

`data/` 保存账号配置、Cookie、浏览器登录资料、任务数据库和运行状态。更新时保留该目录和 `.env`。
