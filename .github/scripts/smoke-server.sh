#!/usr/bin/env bash
# 使用空数据目录验证镜像启动和管理入口，不访问真实业务账号。
set -euo pipefail
image=${1:-vectorizer-server:ci}
container="vectorizer-ci-${GITHUB_RUN_ID:-local}-$$"
admin_password=$(openssl rand -hex 16)
api_key=$(openssl rand -hex 32)
cleanup() {
  result=$?
  trap - EXIT
  if [ "$result" -ne 0 ]; then docker logs "$container" || true; fi
  docker rm -f "$container" >/dev/null 2>&1 || true
  exit "$result"
}
trap cleanup EXIT

docker run -d --name "$container" --shm-size=2g \
  -p 127.0.0.1::8080 \
  -e "ADMIN_PASSWORD=$admin_password" -e "API_KEY=$api_key" \
  "$image" >/dev/null
port=$(docker port "$container" 8080/tcp | sed 's/.*://')
base="http://127.0.0.1:$port"
for attempt in $(seq 1 60); do
  if curl -fsS --max-time 2 "$base/healthz" >/dev/null 2>&1; then break; fi
  sleep 1
done
curl -fsS --max-time 5 "$base/healthz"
for path in / /desktop/vnc.html; do
  status=$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "$base$path")
  test "$status" = 401
  curl -fsS --max-time 5 -u "admin:$admin_password" "$base$path" >/dev/null
done
curl -fsS --max-time 5 -u "admin:$admin_password" "$base/manage/status" \
  | docker exec -i "$container" python -c 'import json,sys; state=json.load(sys.stdin); assert not state["running"]; assert state["accounts"] == []'
docker exec "$container" nginx -t -c /app/nginx.conf
docker exec --user app "$container" chromium --headless --no-sandbox --disable-gpu \
  --disable-dev-shm-usage --no-first-run --dump-dom about:blank \
  | grep -q '<html>'
echo '容器健康、管理鉴权、远程桌面鉴权和 Chromium 启动检查通过。'
