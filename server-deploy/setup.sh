#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077
docker compose version >/dev/null
if [ -f .env ]; then
  echo '已有 .env，保留现有密码和 API 密钥。'
else
  command -v openssl >/dev/null
  admin_password=$(openssl rand -hex 16)
  api_key=$(openssl rand -hex 32)
  cat > .env <<EOF
ADMIN_USER=admin
ADMIN_PASSWORD=${admin_password}
API_KEY=${api_key}
BIND_IP=127.0.0.1
HTTP_PORT=8080
DATA_PATH=./data
TUNNEL_TOKEN=
EOF
  chmod 600 .env
  echo "管理员：admin"
  echo "初始管理密码：${admin_password}"
  echo 'API 密钥已写入 .env，请只配置到你的业务后端。'
fi
mkdir -p data
docker compose config --quiet
echo '配置完成。执行：docker compose up -d --build'
echo '然后通过 SSH 转发访问 http://127.0.0.1:18080，详见部署说明。'
