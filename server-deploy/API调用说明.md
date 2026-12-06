# Vectorizer 服务器版 API 调用说明

本文档对应 `server-deploy` 中的 Linux Docker 部署版 API。接口通过 `http://127.0.0.1:8080` 对外提供，部署到公网时请使用实际配置的 HTTPS 域名。

## 连接和鉴权

除部署健康检查外，业务 API 请求都需要在 HTTP Header 中携带 API Key：

```http
Authorization: Bearer <API_KEY>
```

API Key 来自服务器部署时生成的 `.env` 配置。请将它保存在受信任的服务端，不要放进浏览器前端代码。

```text
本机/SSH 隧道地址：http://127.0.0.1:8080
生产环境地址：    https://<你的 API 域名>
```

示例中使用 `API_BASE` 表示基础地址。所有接口均无额外版本前缀。

## 接口一览

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/status` | 查询服务、队列和账号池状态 |
| `GET` | `/readyz` | 查询 API 是否已准备好接收任务 |
| `POST` | `/add_task` | 上传图片并创建矢量化任务 |
| `GET` | `/try_get?taskid=<任务ID>` | 查询任务状态和完成结果 |
| `GET` | `/get_image?taskid=<任务ID>` | 下载已完成的 EPS 或 SVG 文件 |
| `POST` | `/oss/presign` | 取得 OSS 输入文件上传地址 |

## 1. 查询服务状态

`GET /status`

```bash
curl -sS "$API_BASE/status" \
  -H "Authorization: Bearer $API_KEY"
```

正常响应的外层结构如下：

```json
{
  "code": 0,
  "data": {
    "queue_size": 0,
    "processing": false,
    "active_workers": 0,
    "worker_count": 1,
    "completed_tasks": 0,
    "failed_tasks": 0,
    "queued_tasks": 0,
    "processing_tasks": 0,
    "available_accounts": 1
  }
}
```

`data` 还可能包含 worker 和账号池状态。账号邮箱会脱敏。服务器在暂停接单时，查询状态仍可用。

## 2. 检查 API 就绪状态

`GET /readyz`

```bash
curl -i "$API_BASE/readyz" \
  -H "Authorization: Bearer $API_KEY"
```

`200` 且 `status` 为 `ready` 表示至少有一个可用 worker，任务数据库也已就绪。未就绪时返回 `503` 和 `status: not_ready`。此接口用于 API 运维探测，不代表外部 Vectorizer.ai 账号一定已登录。

## 3. 上传图片并创建任务

### multipart 文件上传

`POST /add_task`，Content-Type 使用 `multipart/form-data`，文件字段名为 `file`。可选表单字段 `format` 为 `eps` 或 `svg`，省略时默认为 `eps`。

```bash
curl -sS "$API_BASE/add_task" \
  -H "Authorization: Bearer $API_KEY" \
  -F "file=@./input.png" \
  -F "format=svg"
```

受理成功时返回任务编号：

```json
{
  "code": 0,
  "id": 123,
  "taskid": 123
}
```

在当前随附的 Nginx 配置中，HTTP 请求体限制为 50 MB。超出限制会收到 `413`。服务内部的文件大小限制也受部署数据目录中的配置影响。

### 从 OSS 图片地址创建任务

也可以直接提交 JSON。`input_url` 必须是 HTTP 或 HTTPS 图片地址，且其主机名必须在服务器配置的允许列表中。`filename` 可选，`format` 可选。

```bash
curl -sS "$API_BASE/add_task" \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "input_url": "https://<允许的图片域名>/input.png",
    "filename": "input.png",
    "format": "svg"
  }'
```

成功响应与 multipart 上传相同，额外带有 `input_storage: "oss"`。如果返回 `400` 且提示主机名不允许，需要在服务端 OSS 输入域名白名单中加入图片地址的主机名。

## 4. 轮询任务状态

`GET /try_get?taskid=<任务ID>`。也兼容查询参数 `id`。

```bash
curl -sS "$API_BASE/try_get?taskid=123" \
  -H "Authorization: Bearer $API_KEY"
```

处理中响应的示例：

```json
{
  "code": 1,
  "status": "processing",
  "phase": "vectorizing",
  "retry_count": 0,
  "message": "处理中"
}
```

常见 `phase` 包括 `queued`、`checking_browser`、`uploading`、`vectorizing`、`exporting`、`downloading_result` 和 `uploading_result`。

完成响应示例：

```json
{
  "code": 0,
  "status": "success",
  "retryable": false,
  "message": "success",
  "channel_id": "<通道ID>",
  "account_id": 1,
  "created_at": 1765000000.0,
  "finished_at": 1765000010.0,
  "retry_count": 0,
  "result_url": "https://<结果地址>",
  "result_object_key": "<OSS对象键>",
  "result_size": 12345,
  "result_storage": "oss"
}
```

`result_url` 等 OSS 字段仅在服务端已启用结果 OSS 存储时出现。结果 URL 可能有有效期，应及时下载或保存文件。

失败响应通常为 `code: -1`、`status: "failed"`，并包含 `message` 和 `retryable`。账号暂时不可用、任务正在切换账号时，任务可能继续保持 `code: 1` 和 `status: "queued"`。

不存在或已过期的任务返回 HTTP `404`。请求中缺少任务 ID 或任务 ID 无效时返回错误响应。

## 5. 下载矢量结果

任务成功后调用 `GET /get_image?taskid=<任务ID>`，响应体是文件数据，Content-Disposition 会提供下载文件名。

```bash
curl -fS "$API_BASE/get_image?taskid=123" \
  -H "Authorization: Bearer $API_KEY" \
  -o result.svg
```

如果提交任务时使用了 `format=eps`，请将输出文件名改为 `result.eps`。服务端不会在下载接口中转换文件格式。任务尚未成功、没有对应任务或本地结果文件不可用时，下载请求返回 `404`。

启用了 OSS 结果存储时，也可以使用 `/try_get` 返回的 `result_url` 获取结果。

## 6. 使用 OSS 预签名地址上传输入图片

此方式适合图片不经由 API 上传的场景。需要服务器已启用 OSS。

### 6.1 申请上传地址

`POST /oss/presign`

```bash
curl -sS "$API_BASE/oss/presign" \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "filename": "input.png",
    "content_type": "image/png"
  }'
```

响应中的 `data` 包含 `upload_url`、`input_url`、`content_type`、`object_key` 和 `expires_in`。预签名有效期当前为 900 秒。

### 6.2 使用 PUT 上传文件

向 `upload_url` 发起 PUT，并且 `Content-Type` 必须与申请预签名时的 `content_type` 相同。

```bash
curl -X PUT "$UPLOAD_URL" \
  -H "Content-Type: image/png" \
  --data-binary "@./input.png"
```

### 6.3 提交矢量化任务

将预签名响应中的 `input_url` 作为 `/add_task` 的 `input_url`：

```bash
curl -sS "$API_BASE/add_task" \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d "{\"input_url\":\"$INPUT_URL\",\"filename\":\"input.png\",\"format\":\"svg\"}"
```

## 常见 HTTP 状态码

| HTTP 状态码 | 含义 |
|---|---|
| `200` | 查询成功、任务已受理或文件下载成功。任务是否完成仍需检查 JSON 的 `code` 和 `status` |
| `400` | 请求字段错误、图片地址无效，或 multipart 文件字段缺失 |
| `401` | 缺少或无效的 Bearer API Key |
| `404` | 任务不存在、已过期，或结果尚不可下载 |
| `413` | 请求体超过代理或服务配置的上传限制 |
| `415` | 上传接口使用了不支持的媒体类型 |
| `503` | API 尚未就绪，或服务暂停接单 |
| `500` | 服务端处理异常。检查部署目录中的服务日志 |

`/try_get` 的处理中任务使用 `code: 1`，这不是 HTTP `200` 错误响应。轮询方应检查 JSON 中的 `code` 和 `status`，在任务成功、失败或请求返回 HTTP 错误时结束轮询。
